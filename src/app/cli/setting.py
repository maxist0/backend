"""`setting list|set|reset`: runtime settings.

Every change is audited (`core.setting_changed`) with the actor `system` and
announced to the running processes; see documentation/runtime-config.md#the-cli.
"""

import argparse
import sys

from sqlalchemy import select

from app.cli._runtime import add_reason_arguments, reason_of, run, runtime_session
from app.core.audit import SYSTEM_ACTOR, AuditReason
from app.core.contract import RuntimeSetting, RuntimeValue
from app.core.runtime import (
    RuntimeConfigError,
    SettingValue,
    reset_setting,
    set_setting,
    setting_env_default,
)


def add_commands(group: argparse.ArgumentParser) -> None:
    """Add the commands of the `setting` group."""
    commands = group.add_subparsers(dest="command", required=True)
    commands.add_parser(
        "list",
        help="every declared setting with its value and where the value comes "
        "from (code, env or admin), and stored undeclared ones",
    ).set_defaults(run=_list)

    change = commands.add_parser(
        "set", help="change a setting; VALUE is read as the declared type"
    )
    change.add_argument("name")
    change.add_argument("value")
    add_reason_arguments(change)
    change.set_defaults(run=_set)

    reset = commands.add_parser("reset", help="return a setting to its default")
    reset.add_argument("name")
    add_reason_arguments(reset)
    reset.set_defaults(run=_reset)


def _list(_args: argparse.Namespace) -> int:
    return run(setting_list())


def _set(args: argparse.Namespace) -> int:
    return run(setting_set(args.name, args.value, reason=reason_of(args)))


def _reset(args: argparse.Namespace) -> int:
    return run(setting_reset(args.name, reason=reason_of(args)))


def parse_value(declaration: RuntimeSetting, text: str) -> RuntimeValue:
    """Read a command-line value as the type of the setting's default.

    Raises:
        RuntimeConfigError: `text` is not a value of that type.
    """
    try:
        return declaration.parse(text)
    except ValueError as exc:
        # The operator's own input, so the message may repeat it.
        raise RuntimeConfigError(f"{exc}, not {text!r}") from None


async def setting_list() -> int:
    """Print every declared setting, its current value, its source and its rules.

    The source is `code`, `env` (its `RUNTIME_*` variable in this process)
    or `admin` (a stored value).
    """
    async with runtime_session() as (db, registry):
        stored = {row.name: row.value for row in await db.scalars(select(SettingValue))}
    width = max(
        (len(name) for name in [*registry.runtime_settings, *stored]), default=0
    )
    for name in sorted(registry.runtime_settings):
        declaration = registry.runtime_settings[name]
        env_default = setting_env_default(name)
        if name in stored:
            value = f"{stored[name]!r} (admin)"
        elif env_default is not None:
            value = f"{env_default!r} (env)"
        else:
            value = f"{declaration.default!r} (code)"
        _line(name.ljust(width), value, _rules(declaration))
    for name in sorted(set(stored) - set(registry.runtime_settings)):
        _line(name.ljust(width), repr(stored[name]), "not declared (ignored)")
    return 0


async def setting_set(
    name: str, text: str, *, reason: AuditReason | None = None
) -> int:
    """Change `name` to `text`, read as the declared type."""
    async with runtime_session() as (db, registry):
        declaration = registry.runtime_settings.get(name)
        # An undeclared name goes through unparsed; the service names it.
        value = text if declaration is None else parse_value(declaration, text)
        stored = await set_setting(db, name, value, actor=SYSTEM_ACTOR, reason=reason)
    _line(f"OK {name} = {stored!r}")
    return 0


async def setting_reset(name: str, *, reason: AuditReason | None = None) -> int:
    """Return `name` to its default: the environment's if set, else the code's."""
    async with runtime_session() as (db, _registry):
        changed = await reset_setting(db, name, actor=SYSTEM_ACTOR, reason=reason)
    _line(f"OK {name} back to its default" if changed else f"{name} was not changed")
    return 0


def _rules(declaration: RuntimeSetting) -> str:
    rules = [type(declaration.default).__name__]
    if declaration.minimum is not None:
        rules.append(f"min {declaration.minimum}")
    if declaration.maximum is not None:
        rules.append(f"max {declaration.maximum}")
    if declaration.choices:
        rules.append("one of " + ", ".join(repr(c) for c in declaration.choices))
    if declaration.public:
        rules.append("public")
    return ", ".join(rules)


def _line(*columns: str) -> None:
    sys.stdout.write("  ".join(column for column in columns if column).rstrip() + "\n")
