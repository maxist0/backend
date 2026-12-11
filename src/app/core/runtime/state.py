"""The process's snapshot of flags and settings, and the functions that read it.

Each process loads the snapshot from PostgreSQL at startup and again on every
change and every `RUNTIME_RELOAD_SECONDS`; a read never touches the database
or Redis. See documentation/runtime-config.md.
"""

import hashlib
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.contract import RuntimeValue
from app.core.logging import get_logger
from app.core.registry import Registry, kill_switch_name
from app.core.runtime.models import FlagOverride, FlagValue, SettingValue, SubjectType

logger = get_logger(__name__)

type OverrideKey = tuple[str, SubjectType, uuid.UUID]


@dataclass(frozen=True, slots=True)
class FlagRule:
    """A flag's switched value; see `FlagValue`."""

    enabled: bool
    rollout_percent: int | None = None


@dataclass(frozen=True, slots=True)
class RuntimeSnapshot:
    """The stored values that differ from the defaults, checked against the registry.

    Attributes:
        flags: Switched flags by name.
        overrides: Override value by flag, subject type and subject id.
        settings: Changed settings by name, already of the declared type.
    """

    flags: Mapping[str, FlagRule] = field(default_factory=dict[str, FlagRule])
    overrides: Mapping[OverrideKey, bool] = field(
        default_factory=dict[OverrideKey, bool]
    )
    settings: Mapping[str, RuntimeValue] = field(
        default_factory=dict[str, RuntimeValue]
    )


class RuntimeNotReadyError(RuntimeError):
    """A flag or setting was read before `install_runtime` ran in this process."""


@dataclass(slots=True)
class _Runtime:
    registry: Registry | None = None
    snapshot: RuntimeSnapshot = field(default_factory=RuntimeSnapshot)
    # `time.monotonic()` of the last successful load; None before the first.
    loaded_at: float | None = None


_runtime = _Runtime()


def install_runtime(
    registry: Registry, snapshot: RuntimeSnapshot | None = None
) -> None:
    """Make `registry` and `snapshot` (default: no changes) this process's state.

    Composition roots call it at startup before the first load; tests call
    it to set values without a database.
    """
    _runtime.registry = registry
    _runtime.snapshot = snapshot or RuntimeSnapshot()
    _runtime.loaded_at = None if snapshot is None else time.monotonic()


def installed_registry() -> Registry:
    """The registry `install_runtime` set.

    Raises:
        RuntimeNotReadyError: `install_runtime` has not run in this process.
    """
    if _runtime.registry is None:
        raise RuntimeNotReadyError(
            "runtime flags and settings are not set up in this process "
            "(install_runtime)"
        )
    return _runtime.registry


def snapshot_age() -> float | None:
    """Seconds since the last successful load; None before the first."""
    if _runtime.loaded_at is None:
        return None
    return time.monotonic() - _runtime.loaded_at


async def read_snapshot(db: AsyncSession, registry: Registry) -> RuntimeSnapshot:
    """Read the stored values and keep those that fit their declaration.

    A row without a declaration (a removed module) is ignored. A stored
    value of the wrong type or out of bounds, and a rollout or override on a
    kill switch, is ignored with an error log: the default applies.
    """
    flags: dict[str, FlagRule] = {}
    for row in await db.scalars(select(FlagValue)):
        if row.name not in registry.flags:
            continue
        percent = row.rollout_percent
        if percent is not None and row.name in registry.kill_switches:
            logger.error("runtime.kill_switch_rollout_ignored", flag=row.name)
            percent = None
        flags[row.name] = FlagRule(enabled=row.enabled, rollout_percent=percent)

    overrides: dict[OverrideKey, bool] = {}
    for override in await db.scalars(select(FlagOverride)):
        if override.flag not in registry.flags:
            continue
        if override.flag in registry.kill_switches:
            logger.error("runtime.kill_switch_override_ignored", flag=override.flag)
            continue
        key = (override.flag, override.subject_type, override.subject_id)
        overrides[key] = override.enabled

    settings: dict[str, RuntimeValue] = {}
    for stored in await db.scalars(select(SettingValue)):
        declaration = registry.runtime_settings.get(stored.name)
        if declaration is None:
            continue
        try:
            settings[stored.name] = declaration.check(stored.value)
        except ValueError:
            logger.error("runtime.invalid_setting_ignored", setting=stored.name)

    return RuntimeSnapshot(
        flags=MappingProxyType(flags),
        overrides=MappingProxyType(overrides),
        settings=MappingProxyType(settings),
    )


async def reload_runtime(session_factory: async_sessionmaker[AsyncSession]) -> None:
    """Load the snapshot from the database and make it current.

    Raises:
        RuntimeNotReadyError: `install_runtime` has not run in this process.
    """
    registry = installed_registry()
    async with session_factory() as db:
        snapshot = await read_snapshot(db, registry)
    _runtime.snapshot = snapshot
    _runtime.loaded_at = time.monotonic()


def rollout_bucket(flag: str, user_id: uuid.UUID) -> int:
    """The user's bucket 0 to 99 for `flag`; differs per flag for the same user."""
    digest = hashlib.sha256(f"{flag}:{user_id}".encode()).digest()
    return int.from_bytes(digest[:8]) % 100


def flag_enabled(
    name: str, *, user_id: uuid.UUID | None = None, org_id: uuid.UUID | None = None
) -> bool:
    """Whether a flag is on for this caller.

    Checked in this order: the user's override, the organization's
    override, the percentage rollout (needs `user_id`), the switched value,
    the declared default.

    Args:
        name: A flag some module declares, for example `news.comments`.
        user_id: The signed-in user, if any.
        org_id: The organization the request acts in, if any.

    Raises:
        LookupError: No module declares `name`.
        RuntimeNotReadyError: `install_runtime` has not run in this process.
    """
    flag = installed_registry().flags.get(name)
    if flag is None:
        raise LookupError(f"flag {name!r} is not declared")
    snapshot = _runtime.snapshot
    for subject_type, subject_id in (
        (SubjectType.USER, user_id),
        (SubjectType.ORG, org_id),
    ):
        if subject_id is not None:
            override = snapshot.overrides.get((name, subject_type, subject_id))
            if override is not None:
                return override
    rule = snapshot.flags.get(name)
    if rule is None:
        return flag.default
    if rule.rollout_percent is not None and user_id is not None:
        return rollout_bucket(name, user_id) < rule.rollout_percent
    return rule.enabled


def module_enabled(module: str) -> bool:
    """Whether a module's kill switch is on; True for `users` and `auth`.

    Raises:
        RuntimeNotReadyError: `install_runtime` has not run in this process.
    """
    flag = kill_switch_name(module)
    if flag not in installed_registry().kill_switches:
        return True
    rule = _runtime.snapshot.flags.get(flag)
    return True if rule is None else rule.enabled


def runtime_setting[T: (bool, int, float, str)](name: str, kind: type[T]) -> T:
    """The current value of a runtime setting.

    Args:
        name: A setting some module declares, for example
            `support.auto_close_days`.
        kind: The declared type; `runtime_setting("x.days", int)`.

    Raises:
        LookupError: No module declares `name`.
        TypeError: `kind` is not the declared type.
        RuntimeNotReadyError: `install_runtime` has not run in this process.
    """
    declaration = installed_registry().runtime_settings.get(name)
    if declaration is None:
        raise LookupError(f"runtime setting {name!r} is not declared")
    # `type(...) is`, not isinstance: a bool setting is no int setting.
    if type(declaration.default) is not kind:
        raise TypeError(
            f"runtime setting {name!r} is {type(declaration.default).__name__}, "
            f"not {kind.__name__}"
        )
    value = _runtime.snapshot.settings.get(name, declaration.default)
    if not isinstance(value, kind):  # pragma: no cover - read_snapshot checked it
        raise TypeError(f"runtime setting {name!r} holds a value of another type")
    return value
