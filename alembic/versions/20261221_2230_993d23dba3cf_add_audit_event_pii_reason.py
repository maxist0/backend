"""add the reason text of an audited change to `audit_event_pii`

An admin change of a log level, a kill switch, a flag or a setting carries a
reason: its category goes into the hashed `details`, its free text into the
new nullable column `audit_event_pii.reason`, outside the hash. The text may
name people, so it is deleted with the rest of the row by `audit_purge_pii`
(after `AUDIT_PII_RETENTION_DAYS`) and by `audit_forget_subject` (account
deletion); both delete whole rows, so neither function changes.

`app_rw` keeps its table-level `INSERT` and `SELECT` on the table, which
cover a new column; `UPDATE` and `DELETE` stay revoked. Adding a nullable
column without a default changes only the catalogue, but it takes an
ACCESS EXCLUSIVE lock for that moment, hence the `lock_timeout`. The
downgrade drops the column and the reason texts with it.

Revision ID: 993d23dba3cf
Revises: 94a038d4720e
Create Date: 2026-12-21 22:30:00.903524+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "993d23dba3cf"
down_revision: str | Sequence[str] | None = "94a038d4720e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add the nullable column `audit_event_pii.reason`."""
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column(
        "audit_event_pii", sa.Column("reason", sa.String(length=500), nullable=True)
    )


def downgrade() -> None:
    """Drop the column with the reason texts."""
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_column("audit_event_pii", "reason")
