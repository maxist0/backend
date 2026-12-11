"""Operator commands: `python -m app.cli <group> <command>`.

Today one command, `audit verify`. It connects with `DATABASE_URL` like the
API. Exit code 0 means success, 1 a failed check, 2 a usage error
(argparse).
"""

import argparse
import asyncio
import sys
from collections.abc import Sequence
from datetime import date, timedelta

from app.core.audit import verify_chains
from app.core.config import get_settings
from app.core.database import build_engine, close_db, create_session_factory, utcnow
from app.core.logging import setup_logging


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m app.cli")
    groups = parser.add_subparsers(dest="group", required=True)

    audit = groups.add_parser("audit", help="the audit trail")
    audit_commands = audit.add_subparsers(dest="command", required=True)
    verify = audit_commands.add_parser(
        "verify",
        help="recompute the hash chains and compare them with the checkpoints",
    )
    verify.add_argument(
        "--from",
        dest="first",
        type=date.fromisoformat,
        help="first chain (UTC day, YYYY-MM-DD); default: AUDIT_RETENTION_DAYS ago",
    )
    verify.add_argument(
        "--to",
        dest="last",
        type=date.fromisoformat,
        help="last chain (UTC day, YYYY-MM-DD); default: today",
    )
    return parser


async def audit_verify(first: date | None, last: date | None) -> int:
    """Verify the audit chains from `first` to `last` and print every problem.

    Returns:
        0 if every chain verifies, else 1.
    """
    settings = get_settings()
    setup_logging(settings)
    today = utcnow().date()
    first = first or today - timedelta(days=settings.AUDIT_RETENTION_DAYS)
    last = last or today
    engine = build_engine(settings)
    try:
        async with create_session_factory(engine)() as db:
            problems = await verify_chains(db, first, last)
    finally:
        await close_db(engine)
    for problem in problems:
        sys.stdout.write(
            f"BROKEN chain={problem.chain.isoformat()} seq={problem.seq} "
            f"problem={problem.problem}\n"
        )
    if problems:
        return 1
    sys.stdout.write(f"OK audit chains {first.isoformat()} to {last.isoformat()}\n")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """Run one command; returns the process exit code."""
    args = _parser().parse_args(argv)
    # Only `audit verify` exists; argparse refused everything else.
    return asyncio.run(
        audit_verify(args.first, args.last), loop_factory=asyncio.SelectorEventLoop
    )


if __name__ == "__main__":
    sys.exit(main())
