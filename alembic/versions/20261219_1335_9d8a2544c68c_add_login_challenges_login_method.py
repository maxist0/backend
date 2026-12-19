"""add login_challenges.login_method

A password login names the account by username or by email address. The
challenge of an account with MFA keeps which one, so the MFA step's
`auth.login_success` event carries `login_method` like a plain login's
(documentation/authentication.md#login-steps).

The column is nullable: challenges opened before this revision have none and
live at most `LOGIN_CHALLENGE_TTL_SECONDS`. Its CHECK constraint (value enum,
ADR 0012) is added `NOT VALID` under a short lock and validated in its own
transaction (`autocommit_block`), the template of revision `9aa625ed85af`.

Revision ID: 9d8a2544c68c
Revises: a279fa6b3df4
Create Date: 2026-12-19 13:35:00.143453+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "9d8a2544c68c"
down_revision: str | Sequence[str] | None = "a279fa6b3df4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Used through op.f(): the final name, which the naming convention would
# otherwise prefix a second time.
_CHECK = "ck_login_challenges_loginmethod"


def upgrade() -> None:
    """Add `login_challenges.login_method` with its value CHECK."""
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column(
        "login_challenges",
        sa.Column("login_method", sa.String(length=16), nullable=True),
    )
    op.create_check_constraint(
        op.f(_CHECK),
        "login_challenges",
        "login_method IN ('username', 'email')",
        postgresql_not_valid=True,
    )
    with op.get_context().autocommit_block():
        op.execute(f"ALTER TABLE login_challenges VALIDATE CONSTRAINT {_CHECK}")


def downgrade() -> None:
    """Drop `login_challenges.login_method` and its CHECK."""
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_column("login_challenges", "login_method")
