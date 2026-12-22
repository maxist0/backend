"""Operator commands: `python -m app.cli [--env ENV] <group> <command>`.

Groups: `db` (bootstrap, migrate, check, setup;
documentation/database.md#the-db-commands), `audit` (verify;
documentation/audit.md), `flag` (list, set, clear, override), `setting`
(list, set, reset; documentation/runtime-config.md#the-cli) and `log-level`
(list, set, clear; documentation/logging.md#runtime-log-levels) and
`superadmin` (set, unset; documentation/permissions.md#the-cli). Exit code 0
means success, 1 a failed check or a refused change, 2 a usage or
configuration error.
"""

import argparse
import os
import sys
from collections.abc import Callable, Sequence

from pydantic import ValidationError

from app.cli import audit, db, flag, log_level, setting, superadmin
from app.core.config import ConfigurationError, Environment, environment_from_os


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m app.cli")
    parser.add_argument(
        "--env",
        choices=[environment.value for environment in Environment],
        help="set ENVIRONMENT for this run; dev also reads .env.local",
    )
    groups = parser.add_subparsers(dest="group", required=True)
    db.add_commands(groups.add_parser("db", help="database roles and migrations"))
    audit.add_commands(groups.add_parser("audit", help="the audit trail"))
    flag.add_commands(groups.add_parser("flag", help="feature flags and kill switches"))
    setting.add_commands(groups.add_parser("setting", help="runtime settings"))
    log_level.add_commands(
        groups.add_parser("log-level", help="log levels per module at runtime")
    )
    superadmin.add_commands(
        groups.add_parser("superadmin", help="the superadmin platform role")
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run one command; returns the process exit code."""
    parser = _parser()
    args = parser.parse_args(argv)
    # Like `run.py dev`: an explicit choice wins over an inherited ENVIRONMENT.
    if args.env is not None:
        os.environ["ENVIRONMENT"] = args.env
    elif not os.environ.get("ENVIRONMENT", "").strip():
        parser.error(
            "ENVIRONMENT is not set: pass --env (for local development: --env dev) "
            "or export ENVIRONMENT"
        )
    # Only the commands of `add_reason_arguments` have the category;
    # `superadmin` has a `--reason` of its own.
    if (
        hasattr(args, "reason_category")
        and args.reason
        and args.reason_category is None
    ):
        parser.error("--reason needs --reason-category")
    run: Callable[[argparse.Namespace], int] = args.run
    try:
        environment_from_os()
        return run(args)
    except (ConfigurationError, ValidationError) as exc:
        # Neither echoes a value: the settings hide their inputs in errors.
        sys.stderr.write(f"error: {exc}\n")
        return 2
