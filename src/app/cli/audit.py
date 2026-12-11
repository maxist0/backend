"""`audit verify`: recompute the audit chains and compare them with the checkpoints."""

import argparse
import asyncio
import sys
from datetime import date, timedelta

from app.core.audit import verify_chains
from app.core.config import get_settings
from app.core.database import build_engine, close_db, create_session_factory, utcnow
from app.core.logging import setup_logging


def add_commands(group: argparse.ArgumentParser) -> None:
    """Add the commands of the `audit` group."""
    commands = group.add_subparsers(dest="command", required=True)
    verify = commands.add_parser(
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
    verify.set_defaults(run=_verify)


def _verify(args: argparse.Namespace) -> int:
    return asyncio.run(
        audit_verify(args.first, args.last), loop_factory=asyncio.SelectorEventLoop
    )


async def audit_verify(first: date | None, last: date | None) -> int:
    """Verify the audit chains from `first` to `last` and print every problem.

    It connects as the application role, like the API.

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
