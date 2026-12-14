"""add the partial index of the live sessions per user and family

Roadmap M1.3: `GET /users/me/sessions` pages a user's live sessions along
`family_id`. `ix_sessions_user_id_family_id_active` covers its filter and
its key; it holds only rows with `is_revoked = false`, so the rotated rows
that pile up per user stay out of it.

The index is built `CONCURRENTLY` in an `autocommit_block()`: it takes SHARE
UPDATE EXCLUSIVE instead of SHARE, so logins and refreshes go on writing
`sessions` meanwhile. The statement cannot run in a transaction, so there
is no `SET LOCAL lock_timeout`: it would end with the commit the block makes.
The migration connection's own `lock_timeout` (5 s, `alembic/env.py`) bounds
the waits instead. A build that fails leaves an invalid index behind; the
upgrade drops it first, so running the revision again succeeds. The
downgrade drops the index the same way; no data changes.

Revision ID: 385cfe40d0f8
Revises: 8f79f00593bc
Create Date: 2026-12-13 18:13:11.415112+00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "385cfe40d0f8"
down_revision: str | Sequence[str] | None = "8f79f00593bc"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_INDEX = "ix_sessions_user_id_family_id_active"


def upgrade() -> None:
    """Build the partial index without blocking writes to `sessions`."""
    with op.get_context().autocommit_block():
        op.drop_index(
            _INDEX, table_name="sessions", postgresql_concurrently=True, if_exists=True
        )
        op.create_index(
            _INDEX,
            "sessions",
            ["user_id", "family_id"],
            unique=False,
            postgresql_where="is_revoked = false",
            postgresql_concurrently=True,
        )


def downgrade() -> None:
    """Drop the partial index without blocking writes to `sessions`."""
    with op.get_context().autocommit_block():
        op.drop_index(_INDEX, table_name="sessions", postgresql_concurrently=True)
