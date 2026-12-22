"""`log-level list|set|clear`: a module's log level in every process, for a while.

Every change is audited (`core.log_level_changed`) with the actor `system`
and announced to the running processes; see
documentation/logging.md#runtime-log-levels.
"""

import argparse
import logging
import re
import sys

from app.cli._runtime import add_reason_arguments, control_session, reason_of, run
from app.core.audit import SYSTEM_ACTOR, AuditReason
from app.core.config import get_settings
from app.core.log_levels import (
    CORE_TARGET,
    LEVELS,
    MAX_TTL_SECONDS,
    LogLevelOverride,
    clear_log_level,
    list_log_levels,
    log_targets,
    set_log_level,
)
from app.core.logging import root_level
from app.core.runtime import installed_registry

DEFAULT_TTL = "15m"
_TTL = re.compile(r"(\d+)([smh])")
_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600}


def add_commands(group: argparse.ArgumentParser) -> None:
    """Add the commands of the `log-level` group."""
    commands = group.add_subparsers(dest="command", required=True)
    listing = commands.add_parser(
        "list", help="every target with its current level and where it comes from"
    )
    listing.add_argument(
        "--active", action="store_true", help="only the overrides and the time left"
    )
    listing.set_defaults(run=_list)

    change = commands.add_parser(
        "set", help="set a target's level in every process until the TTL ends"
    )
    change.add_argument("target", help="a module name, 'core' or 'core.<area>'")
    change.add_argument("level", type=str.upper, choices=LEVELS)
    change.add_argument(
        "--ttl",
        type=parse_ttl,
        default=DEFAULT_TTL,
        help=f"how long, as 30s, 10m or 1h; at most 1h (default {DEFAULT_TTL})",
    )
    add_reason_arguments(change)
    change.set_defaults(run=_set)

    clear = commands.add_parser(
        "clear", help="return a target to LOG_LEVEL in every process now"
    )
    clear.add_argument("target")
    add_reason_arguments(clear)
    clear.set_defaults(run=_clear)


def parse_ttl(value: str) -> int:
    """`30s`, `10m` or `1h` in seconds, at most one hour.

    Raises:
        argparse.ArgumentTypeError: Another format, zero, or more than 1 h.
    """
    match = _TTL.fullmatch(value.strip().lower())
    if match is None:
        raise argparse.ArgumentTypeError("use a number with s, m or h: 30s, 10m, 1h")
    seconds = int(match[1]) * _UNIT_SECONDS[match[2]]
    if not 1 <= seconds <= MAX_TTL_SECONDS:
        raise argparse.ArgumentTypeError("the TTL must be between 1s and 1h")
    return seconds


def _list(args: argparse.Namespace) -> int:
    return run(log_level_list(active_only=args.active))


def _set(args: argparse.Namespace) -> int:
    return run(
        log_level_set(
            args.target, args.level, ttl_seconds=args.ttl, reason=reason_of(args)
        )
    )


def _clear(args: argparse.Namespace) -> int:
    return run(log_level_clear(args.target, reason=reason_of(args)))


async def log_level_list(*, active_only: bool) -> int:
    """Print every target with its effective level, or only the overrides.

    A target without an override logs at `LOG_LEVEL` (as this command's
    environment sets it); a `core.<area>` inherits an override of `core`.
    """
    async with control_session() as (_db, client):
        overrides = {o.target: o for o in await list_log_levels(client)}
        targets = log_targets(installed_registry())
    if active_only:
        if not overrides:
            _line("no overrides; every process logs at LOG_LEVEL")
            return 0
        targets = [target for target in targets if target in overrides]
    default = logging.getLevelName(root_level(get_settings()))
    width = max(len(target) for target in targets)
    for target in targets:
        level, source = _effective(target, overrides, default)
        _line(target.ljust(width), level.ljust(7), source)
    return 0


async def log_level_set(
    target: str, level: str, *, ttl_seconds: int, reason: AuditReason | None = None
) -> int:
    """Set `target` to `level` for `ttl_seconds`."""
    async with control_session() as (db, client):
        stored = await set_log_level(
            db,
            client,
            target,
            level,
            ttl_seconds=ttl_seconds,
            actor=SYSTEM_ACTOR,
            reason=reason,
        )
    _line(f"OK {target} {stored} for {_duration(ttl_seconds)}")
    return 0


async def log_level_clear(target: str, *, reason: AuditReason | None = None) -> int:
    """Remove the override of `target`."""
    async with control_session() as (db, client):
        changed = await clear_log_level(
            db, client, target, actor=SYSTEM_ACTOR, reason=reason
        )
    _line(f"OK {target} back to LOG_LEVEL" if changed else f"{target} has no override")
    return 0


def _effective(
    target: str, overrides: dict[str, LogLevelOverride], default: str
) -> tuple[str, str]:
    """The level `target` logs at, and where that level comes from."""
    own = overrides.get(target)
    if own is not None:
        return own.level, f"override, {_duration(own.ttl_seconds)} left"
    parent = overrides.get(CORE_TARGET)
    if parent is not None and target.startswith(f"{CORE_TARGET}."):
        return parent.level, f"from {CORE_TARGET}"
    return default, "LOG_LEVEL"


def _duration(seconds: float) -> str:
    """`9m 58s`, `45s`, `1h 0m 0s`: whole seconds, rounded up."""
    total = max(0, int(-(-seconds // 1)))
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}h {minutes}m {secs}s"
    if minutes:
        return f"{minutes}m {secs}s"
    return f"{secs}s"


def _line(*columns: str) -> None:
    sys.stdout.write("  ".join(column for column in columns if column).rstrip() + "\n")
