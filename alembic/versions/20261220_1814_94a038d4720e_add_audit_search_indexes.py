"""add the partial indexes of the audit search by organization and request

Roadmap M2.3: the admin search filters `audit_events` by `org_id` (newest
first) and by `request_id`. Most events carry neither, so both indexes hold
only the rows that do (`WHERE ... IS NOT NULL`).

The indexes are built `CONCURRENTLY` in an `autocommit_block()`: they take
SHARE UPDATE EXCLUSIVE instead of SHARE, so requests go on inserting audit
events meanwhile. The statement cannot run in a transaction, so there is no
`SET LOCAL lock_timeout`: it would end with the commit the block makes. The
migration connection's own `lock_timeout` (5 s, `alembic/env.py`) bounds the
waits instead. A build that fails leaves an invalid index behind; the
upgrade drops it first, so running the revision again succeeds. The
downgrade drops the indexes the same way; no data changes.

Revision ID: 94a038d4720e
Revises: f443be92b8a4
Create Date: 2026-12-20 18:14:29.522510+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "94a038d4720e"
down_revision: str | Sequence[str] | None = "f443be92b8a4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ORG_INDEX = "ix_audit_events_org_id_occurred_at"
_REQUEST_INDEX = "ix_audit_events_request_id"


def upgrade() -> None:
    """Build both partial indexes without blocking inserts into `audit_events`."""
    with op.get_context().autocommit_block():
        for index in (_ORG_INDEX, _REQUEST_INDEX):
            op.drop_index(
                index,
                table_name="audit_events",
                postgresql_concurrently=True,
                if_exists=True,
            )
        op.create_index(
            _ORG_INDEX,
            "audit_events",
            ["org_id", "occurred_at"],
            unique=False,
            postgresql_where=sa.text("org_id IS NOT NULL"),
            postgresql_concurrently=True,
        )
        op.create_index(
            _REQUEST_INDEX,
            "audit_events",
            ["request_id"],
            unique=False,
            postgresql_where=sa.text("request_id IS NOT NULL"),
            postgresql_concurrently=True,
        )


def downgrade() -> None:
    """Drop both partial indexes without blocking inserts into `audit_events`."""
    with op.get_context().autocommit_block():
        for index in (_REQUEST_INDEX, _ORG_INDEX):
            op.drop_index(
                index, table_name="audit_events", postgresql_concurrently=True
            )
