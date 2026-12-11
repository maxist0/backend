"""Runtime log levels: the overrides in Redis and their effect on this process.

Overrides live in one Redis hash, one field per target, each holding its level
and its expiry on the Redis server's clock; each process applies them to its
stdlib loggers and reverts each one on its own timer when it expires. See
documentation/logging.md#runtime-log-levels.
"""

import asyncio
import functools
import logging
import pkgutil
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

import redis.asyncio as redis

from app.core.logging import get_logger
from app.core.registry import Registry
from app.core.runtime.state import installed_registry

logger = get_logger(__name__)

LOG_LEVELS_KEY = "app:log_levels"
MAX_TTL_SECONDS = 3600
LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR")
CORE_TARGET = "core"

# A field holds `<LEVEL>:<expiry in Unix milliseconds of the Redis clock>`.
# Expiry per field (HEXPIRE) would need Redis 7.4; this works on any version.
_SEPARATOR = ":"

type Notify = Callable[[], Awaitable[None]]


class LogLevelError(ValueError):
    """A log-level change the rules do not allow; the message names the reason."""


@dataclass(frozen=True, slots=True)
class LogLevelOverride:
    """One stored override.

    Attributes:
        target: `<module>`, `core` or `core.<area>`.
        logger: The stdlib logger the target names (`app.modules.<module>`).
        level: One of `LEVELS`.
        ttl_seconds: The time left until Redis drops it.
    """

    target: str
    logger: str
    level: str
    ttl_seconds: float


@dataclass(frozen=True, slots=True)
class _Active:
    logger: str
    level: str
    # On the event loop's clock (`loop.time()`).
    deadline: float


@dataclass(slots=True)
class _State:
    active: dict[str, _Active]
    timer: asyncio.TimerHandle | None = None
    notify: Notify | None = None


_state = _State(active={})


@functools.cache
def core_areas() -> frozenset[str]:
    """The top-level submodules and packages of `app.core`."""
    core_dir = Path(__file__).resolve().parent.parent
    return frozenset(module.name for module in pkgutil.iter_modules([str(core_dir)]))


def logger_name(target: str, registry: Registry) -> str:
    """The stdlib logger a target names.

    Raises:
        LogLevelError: `target` is neither a registered module, `core`, nor
            `core.<area>` of an existing core area.
    """
    if target == CORE_TARGET:
        return "app.core"
    area = target.removeprefix(f"{CORE_TARGET}.")
    if area != target and area in core_areas():
        return f"app.core.{area}"
    if target in {module.name for module in registry.modules}:
        return f"app.modules.{target}"
    raise LogLevelError(
        f"unknown target {target!r}: use a module name, {CORE_TARGET!r} "
        f"or '{CORE_TARGET}.<area>'"
    )


def log_targets(registry: Registry) -> list[str]:
    """Every target, in order: the modules of `MODULES`, `core`, each `core.<area>`."""
    return [
        *(module.name for module in registry.modules),
        CORE_TARGET,
        *(f"{CORE_TARGET}.{area}" for area in sorted(core_areas())),
    ]


def check_level(level: str) -> str:
    """Return `level` in upper case.

    Raises:
        LogLevelError: It is not one of `LEVELS`.
    """
    upper = level.upper()
    if upper not in LEVELS:
        raise LogLevelError(f"level must be one of {', '.join(LEVELS)}")
    return upper


def check_ttl(ttl_seconds: int) -> int:
    """Return `ttl_seconds` if it lies between 1 s and `MAX_TTL_SECONDS`.

    Raises:
        LogLevelError: It is out of bounds.
    """
    if not 1 <= ttl_seconds <= MAX_TTL_SECONDS:
        raise LogLevelError(f"ttl must be between 1 s and {MAX_TTL_SECONDS} s")
    return ttl_seconds


def install_log_levels(*, notify: Notify | None) -> None:
    """Set how a change is announced to every process (`app.core.control`).

    Without it the other processes see a change with their next periodic
    refresh.
    """
    _state.notify = notify


async def announce_log_levels() -> None:
    """Tell every process to re-read the overrides; call it after the commit."""
    if _state.notify is not None:
        await _state.notify()


async def redis_now_ms(client: redis.Redis) -> int:
    """The Redis server's clock in Unix milliseconds; the one every process shares."""
    seconds, microseconds = await client.time()
    return int(seconds) * 1000 + int(microseconds) // 1000


def encode_override(level: str, expires_at_ms: int) -> str:
    """The stored value of a field: `<LEVEL>:<expiry in Unix milliseconds>`."""
    return f"{level}{_SEPARATOR}{expires_at_ms}"


def decode_override(value: bytes | str) -> tuple[str, int]:
    """Level and expiry of a stored field.

    Raises:
        LogLevelError: The value is not `<LEVEL>:<milliseconds>`.
    """
    level, separator, expires = _text(value).partition(_SEPARATOR)
    if not separator or not expires.isdigit():
        raise LogLevelError("malformed override")
    return check_level(level), int(expires)


async def read_overrides(
    client: redis.Redis, registry: Registry
) -> list[LogLevelOverride]:
    """Read the stored overrides that have not expired and fit the rules.

    An entry with an unknown target, a malformed value or an expiry more
    than `MAX_TTL_SECONDS` away was not written by `set_log_level`; it is
    ignored with an error log. An expired entry is skipped silently.

    Raises:
        redis.RedisError: Redis is unreachable.
    """
    now_ms = await redis_now_ms(client)
    stored = await client.hgetall(LOG_LEVELS_KEY)
    overrides: list[LogLevelOverride] = []
    for field, value in stored.items():
        target = _text(field)
        try:
            name = logger_name(target, registry)
            level, expires_at_ms = decode_override(value)
        except LogLevelError:
            logger.error("logging.invalid_override_ignored", target=target[:64])
            continue
        left_ms = expires_at_ms - now_ms
        if left_ms <= 0:
            continue
        if left_ms > MAX_TTL_SECONDS * 1000:
            logger.error("logging.override_without_bound_ignored", target=target)
            continue
        overrides.append(LogLevelOverride(target, name, level, left_ms / 1000))
    return overrides


def apply_overrides(overrides: Iterable[LogLevelOverride]) -> None:
    """Make `overrides` the only overridden levels of this process.

    Loggers no longer overridden go back to `NOTSET` (they inherit the root
    level of `LOG_LEVEL`). Each override reverts on its own when its TTL
    ends, without Redis. Needs a running event loop.
    """
    now = asyncio.get_running_loop().time()
    _set_active(
        {o.target: _Active(o.logger, o.level, now + o.ttl_seconds) for o in overrides}
    )


async def refresh_log_levels(client: redis.Redis) -> None:
    """The control-channel handler: read the overrides and apply them.

    While Redis is unreachable the current levels stay and still revert on
    time.
    """
    try:
        overrides = await read_overrides(client, installed_registry())
    except redis.RedisError as exc:
        logger.warning("logging.overrides_unavailable", error_type=type(exc).__name__)
        return
    apply_overrides(overrides)


def _text(value: bytes | str) -> str:
    """A reply of the client, which returns bytes (no `decode_responses`)."""
    return value.decode("utf-8", "replace") if isinstance(value, bytes) else value


def reset_log_levels() -> None:
    """Revert every override of this process at once (tests)."""
    _set_active({})


def _set_active(wanted: dict[str, _Active]) -> None:
    for target, active in _state.active.items():
        if target not in wanted:
            logging.getLogger(active.logger).setLevel(logging.NOTSET)
            logger.info("logging.level_reverted", target=target)
    for target, active in wanted.items():
        current = _state.active.get(target)
        if current is None or current.level != active.level:
            logging.getLogger(active.logger).setLevel(active.level)
            logger.info(
                "logging.level_applied",
                target=target,
                # Not `level`: structlog puts the record's own level there.
                new_level=active.level,
                expires_in_seconds=round(
                    active.deadline - asyncio.get_running_loop().time()
                ),
            )
    _state.active = wanted
    if _state.timer is not None:
        _state.timer.cancel()
        _state.timer = None
    if wanted:
        deadline = min(active.deadline for active in wanted.values())
        _state.timer = asyncio.get_running_loop().call_at(
            deadline, _expire_until, deadline
        )


def _expire_until(deadline: float) -> None:
    """Drop the overrides due by `deadline`, the time the timer was set for.

    Compared with the timer's own deadline, not the clock: asyncio may run a
    timer up to one clock resolution early.
    """
    _state.timer = None
    _set_active(
        {
            target: active
            for target, active in _state.active.items()
            if active.deadline > deadline
        }
    )
