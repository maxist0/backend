"""`superadmin set|unset <email>`: the first platform role, before any admin UI.

Each change is audited (`core.platform_role_granted`,
`core.platform_role_revoked`) with the actor `system`. `set` refuses an
account that is inactive, unverified or has no second factor; see
documentation/permissions.md#the-cli.
"""

import argparse
import sys

from app.cli._runtime import app_session, run
from app.core import AppError
from app.modules.permissions import service


def add_commands(group: argparse.ArgumentParser) -> None:
    """Add the commands of the `superadmin` group."""
    commands = group.add_subparsers(dest="command", required=True)
    grant = commands.add_parser(
        "set", help="make an account a superadmin from now on, open-ended"
    )
    grant.add_argument("email")
    grant.add_argument("--reason", help="why; stored in the role's history")
    grant.set_defaults(run=_set)

    revoke = commands.add_parser(
        "unset", help="end every active and scheduled superadmin role of an account"
    )
    revoke.add_argument("email")
    revoke.add_argument("--reason", help="why; stored in the role's history")
    revoke.set_defaults(run=_unset)


def _set(args: argparse.Namespace) -> int:
    return run(superadmin_set(args.email, args.reason))


def _unset(args: argparse.Namespace) -> int:
    return run(superadmin_unset(args.email, args.reason))


async def superadmin_set(email: str, reason: str | None) -> int:
    """Grant the superadmin role; prints the user and assignment id."""
    async with app_session() as db:
        try:
            assignment = await service.set_superadmin(db, email, reason)
        except AppError as exc:
            sys.stderr.write(f"error: {exc.code}: {exc.detail}\n")
            return 1
    sys.stdout.write(
        f"superadmin granted: user {assignment.user_id}, assignment {assignment.id}\n"
    )
    return 0


async def superadmin_unset(email: str, reason: str | None) -> int:
    """Revoke the superadmin role; prints how many assignments ended."""
    async with app_session() as db:
        try:
            revoked = await service.unset_superadmin(db, email, reason)
        except AppError as exc:
            sys.stderr.write(f"error: {exc.code}: {exc.detail}\n")
            return 1
    sys.stdout.write(f"superadmin assignments revoked: {revoked}\n")
    return 0
