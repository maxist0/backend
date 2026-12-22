"""`flag list|set|clear|override`: feature flags and kill switches.

Every change is audited (`core.flag_changed`, `core.flag_override_changed`)
with the actor `system` and announced to the running processes; see
documentation/runtime-config.md#the-cli.
"""

import argparse
import sys
import uuid

from sqlalchemy import func, select

from app.cli._runtime import add_reason_arguments, reason_of, run, runtime_session
from app.core.audit import SYSTEM_ACTOR, AuditReason
from app.core.runtime import (
    FlagOverride,
    FlagValue,
    SubjectType,
    clear_flag,
    clear_flag_override,
    set_flag,
    set_flag_override,
)

_SWITCH = {"on": True, "off": False}


def add_commands(group: argparse.ArgumentParser) -> None:
    """Add the commands of the `flag` group."""
    commands = group.add_subparsers(dest="command", required=True)
    commands.add_parser(
        "list", help="every declared flag with its value, and stored undeclared ones"
    ).set_defaults(run=_list)

    switch = commands.add_parser("set", help="switch a flag for everyone")
    switch.add_argument("name")
    switch.add_argument("value", choices=sorted(_SWITCH))
    switch.add_argument(
        "--rollout",
        type=int,
        metavar="PERCENT",
        help="0 to 100: that share of signed-in users gets the flag on, the "
        "rest off; anonymous callers get VALUE. Not for kill switches",
    )
    add_reason_arguments(switch)
    switch.set_defaults(run=_set)

    clear = commands.add_parser(
        "clear", help="return a flag to its declared default; overrides stay"
    )
    clear.add_argument("name")
    add_reason_arguments(clear)
    clear.set_defaults(run=_clear)

    override = commands.add_parser(
        "override", help="set or clear a flag's value for one user or organization"
    )
    override.add_argument("name")
    subject = override.add_mutually_exclusive_group(required=True)
    subject.add_argument("--user", type=uuid.UUID, metavar="USER_ID")
    subject.add_argument("--org", type=uuid.UUID, metavar="ORG_ID")
    override.add_argument("value", choices=[*sorted(_SWITCH), "clear"])
    add_reason_arguments(override)
    override.set_defaults(run=_override)


def _list(_args: argparse.Namespace) -> int:
    return run(flag_list())


def _set(args: argparse.Namespace) -> int:
    return run(
        flag_set(
            args.name,
            enabled=_SWITCH[args.value],
            rollout=args.rollout,
            reason=reason_of(args),
        )
    )


def _clear(args: argparse.Namespace) -> int:
    return run(flag_clear(args.name, reason=reason_of(args)))


def _override(args: argparse.Namespace) -> int:
    if args.user is not None:
        subject: tuple[SubjectType, uuid.UUID] = (SubjectType.USER, args.user)
    else:
        subject = (SubjectType.ORG, args.org)
    value: bool | None = _SWITCH.get(args.value)
    return run(flag_override(args.name, subject, enabled=value, reason=reason_of(args)))


async def flag_list() -> int:
    """Print every declared flag, its current global value and notes."""
    async with runtime_session() as (db, registry):
        stored = {row.name: row for row in await db.scalars(select(FlagValue))}
        counts = await db.execute(
            select(FlagOverride.flag, func.count()).group_by(FlagOverride.flag)
        )
        overrides: dict[str, int] = dict(counts.all())
    width = max((len(name) for name in [*registry.flags, *stored]), default=0)
    for name in sorted(registry.flags):
        flag = registry.flags[name]
        row = stored.get(name)
        value = (
            _on_off(flag.default) + " (default)"
            if row is None
            else _on_off(row.enabled)
        )
        notes: list[str] = []
        if name in registry.kill_switches:
            notes.append("kill switch")
        if row is not None and row.rollout_percent is not None:
            notes.append(f"rollout {row.rollout_percent}%")
        if overrides.get(name):
            notes.append(f"{overrides[name]} overrides")
        if flag.public:
            notes.append("public")
        _line(name.ljust(width), value, ", ".join(notes))
    for name in sorted(set(stored) - set(registry.flags)):
        _line(
            name.ljust(width), _on_off(stored[name].enabled), "not declared (ignored)"
        )
    return 0


async def flag_set(
    name: str,
    *,
    enabled: bool,
    rollout: int | None,
    reason: AuditReason | None = None,
) -> int:
    """Switch `name` for everyone, optionally with a percentage rollout."""
    async with runtime_session() as (db, _registry):
        await set_flag(
            db,
            name,
            enabled=enabled,
            rollout_percent=rollout,
            actor=SYSTEM_ACTOR,
            reason=reason,
        )
    share = "" if rollout is None else f" (rollout {rollout}%)"
    _line(f"OK {name} {_on_off(enabled)}{share}")
    return 0


async def flag_clear(name: str, *, reason: AuditReason | None = None) -> int:
    """Return `name` to its declared default."""
    async with runtime_session() as (db, _registry):
        changed = await clear_flag(db, name, actor=SYSTEM_ACTOR, reason=reason)
    _line(f"OK {name} back to its default" if changed else f"{name} was not switched")
    return 0


async def flag_override(
    name: str,
    subject: tuple[SubjectType, uuid.UUID],
    *,
    enabled: bool | None,
    reason: AuditReason | None = None,
) -> int:
    """Set (`enabled` True or False) or clear (None) one override of `name`."""
    subject_type, subject_id = subject
    target = f"{subject_type.value} {subject_id}"
    async with runtime_session() as (db, _registry):
        if enabled is None:
            changed = await clear_flag_override(
                db, name, subject_type, subject_id, actor=SYSTEM_ACTOR, reason=reason
            )
            _line(
                f"OK {name} override for {target} cleared"
                if changed
                else f"{name} has no override for {target}"
            )
            return 0
        await set_flag_override(
            db,
            name,
            subject_type,
            subject_id,
            enabled=enabled,
            actor=SYSTEM_ACTOR,
            reason=reason,
        )
    _line(f"OK {name} {_on_off(enabled)} for {target}")
    return 0


def _on_off(value: bool) -> str:  # noqa: FBT001 - a value to print
    return "on" if value else "off"


def _line(*columns: str) -> None:
    sys.stdout.write("  ".join(column for column in columns if column).rstrip() + "\n")
