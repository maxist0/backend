"""`setting list|set|reset`: runtime settings.

Every change is audited (`core.setting_changed`) with the actor `system` and
announced to the running processes; see documentation/runtime-config.md#the-cli.
"""

import argparse
import sys

from sqlalchemy import select

from app.cli._runtime import run, runtime_session
from app.core.audit import SYSTEM_ACTOR
from app.core.contract import RuntimeSetting, RuntimeValue
from app.core.runtime import (
    RuntimeConfigError,
    SettingValue,
    reset_setting,
    set_setting,
)

_TRUE = {"true", "on", "yes", "1"}
_FALSE = {"false", "off", "no", "0"}


def add_commands(group: argparse.ArgumentParser) -> None:
    """Add the commands of the `setting` group."""
    commands = group.add_subparsers(dest="command", required=True)
    commands.add_parser(
        "list",
        help="every declared setting with its value, and stored undeclared ones",
    ).set_defaults(run=_list)

    change = commands.add_parser(
        "set", help="change a setting; VALUE is read as the declared type"
    )
    change.add_argument("name")
    change.add_argument("value")
    change.set_defaults(run=_set)

    reset = commands.add_parser("reset", help="return a setting to its default")
    reset.add_argument("name")
    reset.set_defaults(run=_reset)


def _list(_args: argparse.Namespace) -> int:
    return run(setting_list())


def _set(args: argparse.Namespace) -> int:
    return run(setting_set(args.name, args.value))


def _reset(args: argparse.Namespace) -> int:
    return run(setting_reset(args.name))


def parse_value(declaration: RuntimeSetting, text: str) -> RuntimeValue:
    """Read a command-line value as the type of the setting's default.

    Raises:
        RuntimeConfigError: `text` is not a value of that type.
    """
    kind = type(declaration.default)
    try:
        if kind is bool:
            if text.lower() in _TRUE:
                return True
            if text.lower() in _FALSE:
                return False
            raise ValueError(text)  # noqa: TRY301 - the same message as int() and float()
        if kind is int:
            return int(text)
        if kind is float:
            return float(text)
    except ValueError:
        raise RuntimeConfigError(
            f"{declaration.name} takes {kind.__name__}, not {text!r}"
        ) from None
    return text


async def setting_list() -> int:
    """Print every declared setting, its current value and its rules."""
    async with runtime_session() as (db, registry):
        stored = {row.name: row.value for row in await db.scalars(select(SettingValue))}
    width = max(
        (len(name) for name in [*registry.runtime_settings, *stored]), default=0
    )
    for name in sorted(registry.runtime_settings):
        declaration = registry.runtime_settings[name]
        value = (
            f"{declaration.default!r} (default)"
            if name not in stored
            else repr(stored[name])
        )
        _line(name.ljust(width), value, _rules(declaration))
    for name in sorted(set(stored) - set(registry.runtime_settings)):
        _line(name.ljust(width), repr(stored[name]), "not declared (ignored)")
    return 0


async def setting_set(name: str, text: str) -> int:
    """Change `name` to `text`, read as the declared type."""
    async with runtime_session() as (db, registry):
        declaration = registry.runtime_settings.get(name)
        # An undeclared name goes through unparsed; the service names it.
        value = text if declaration is None else parse_value(declaration, text)
        stored = await set_setting(db, name, value, actor=SYSTEM_ACTOR)
    _line(f"OK {name} = {stored!r}")
    return 0


async def setting_reset(name: str) -> int:
    """Return `name` to its declared default."""
    async with runtime_session() as (db, _registry):
        changed = await reset_setting(db, name, actor=SYSTEM_ACTOR)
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
