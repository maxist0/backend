"""move password_credentials.must_change to users.password_change_required

A forced password change is now enforced: `CurrentUser` refuses the account
with 403 until the password changes. `CurrentUser` reads only `users` (the
users module never reads the auth module's tables), so the flag moves there,
next to `password_changed_at`, and the check costs no query.

The upgrade adds the column with a constant default (a catalog change in
PostgreSQL 11+, no table rewrite), copies the flag of every credential that
has it, and drops the old column. It holds ACCESS EXCLUSIVE locks on `users`
and `password_credentials` until this revision commits (each revision
commits on its own); a lock wait gives up after 5 s (`lock_timeout`), and
the migration can be run again. The downgrade takes both locks first, in
the application's order (`users`, then `password_credentials`), restores
`must_change` with the values of `users`, and removes the server default the
upgrade needs for existing rows again, as the baseline had none.

Not expand/contract: code before this revision reads `must_change`, code
after it `password_change_required`, so deploy the code with the migration.
There is no production data yet.

Revision ID: 668c82d91fef
Revises: a575b88f3e52
Create Date: 2026-12-07 20:35:56.484848+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "668c82d91fef"
down_revision: str | Sequence[str] | None = "a575b88f3e52"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add `users.password_change_required`, copy `must_change`, drop it."""
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column(
        "users",
        sa.Column(
            "password_change_required",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
    )
    op.execute(
        "UPDATE users SET password_change_required = true "
        "FROM password_credentials pc "
        "WHERE pc.user_id = users.id AND pc.must_change"
    )
    op.drop_column("password_credentials", "must_change")


def downgrade() -> None:
    """Restore `password_credentials.must_change` from `users`, drop the new column."""
    op.execute("SET LOCAL lock_timeout = '5s'")
    # Both locks first, in the order the application takes them.
    op.execute("LOCK TABLE users, password_credentials IN ACCESS EXCLUSIVE MODE")
    op.add_column(
        "password_credentials",
        sa.Column(
            "must_change",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
    )
    op.execute(
        "UPDATE password_credentials SET must_change = true "
        "FROM users u "
        "WHERE u.id = password_credentials.user_id AND u.password_change_required"
    )
    op.alter_column("password_credentials", "must_change", server_default=None)
    op.drop_column("users", "password_change_required")
