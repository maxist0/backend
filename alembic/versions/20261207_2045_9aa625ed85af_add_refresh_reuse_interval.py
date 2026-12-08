"""add sessions.replaced_by_id and the audit event refresh_reuse_tolerated

The refresh reuse interval: a rotated refresh token presented again within
`REFRESH_TOKEN_REUSE_INTERVAL_SECONDS` gets a new pair once, while its
successor is unused. `sessions.replaced_by_id` points from a replaced
session to its successor, so the gate can check that successor in one
statement. It is a plain uuid without a foreign key: it is only followed by
primary key, and the row that points is never deleted after the row it
points at, so a self-referencing key would only add work to the cleanup.
NULL for existing rows: their rotations predate the interval, so they are
never tolerated.

The audit log's CHECK constraint gets the value `refresh_reuse_tolerated`
(value enums, ADR 0012). The new constraint is added `NOT VALID`, which is a
catalog change under a short ACCESS EXCLUSIVE lock, and validated in its
own transaction (`autocommit_block`), which scans the table under SHARE
UPDATE EXCLUSIVE only, so reads and writes go on meanwhile. This is the
template for every enum change on a large table. Each revision commits on
its own, so the autocommit block commits only this revision's earlier
statements; every lock wait gives up after 5 s (`lock_timeout`).

The downgrade works in the application's lock order, `sessions` before
`auth_audit_log`: it turns `superseded` back into `rotated` (code before
this revision treats only `rotated` as reuse) and drops the column, then
maps `refresh_reuse_tolerated` rows to `session_revoked` (a tolerated reuse
revokes the superseded session) and restores the old constraint.

Revision ID: 9aa625ed85af
Revises: 668c82d91fef
Create Date: 2026-12-07 20:45:31.938104+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "9aa625ed85af"
down_revision: str | Sequence[str] | None = "668c82d91fef"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Used through op.f(): the final name, which the naming convention would
# otherwise prefix a second time.
_AUDIT_CHECK = "ck_auth_audit_log_auditeventtype"
_AUDIT_VALUES = (
    "register",
    "login_success",
    "login_failed",
    "account_locked",
    "account_unlocked",
    "email_verification_sent",
    "email_verified",
    "email_changed",
    "password_changed",
    "password_reset_requested",
    "password_reset_completed",
    "session_revoked",
    "account_deactivated",
    "account_reactivated",
    "password_change_forced",
    "account_locked_notice_sent",
)
_NEW_VALUE = "refresh_reuse_tolerated"


def _event_type_check(values: Sequence[str]) -> str:
    return "event_type IN (" + ", ".join(f"'{value}'" for value in values) + ")"


def upgrade() -> None:
    """Add `sessions.replaced_by_id` and allow the new audit event."""
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column("sessions", sa.Column("replaced_by_id", sa.Uuid(), nullable=True))
    op.drop_constraint(op.f(_AUDIT_CHECK), "auth_audit_log", type_="check")
    op.create_check_constraint(
        op.f(_AUDIT_CHECK),
        "auth_audit_log",
        _event_type_check((*_AUDIT_VALUES, _NEW_VALUE)),
        postgresql_not_valid=True,
    )
    with op.get_context().autocommit_block():
        op.execute(f"ALTER TABLE auth_audit_log VALIDATE CONSTRAINT {_AUDIT_CHECK}")


def downgrade() -> None:
    """Undo `superseded` and the column, then the audit event and its CHECK."""
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        "UPDATE sessions SET revoke_reason = 'rotated' "
        "WHERE revoke_reason = 'superseded'"
    )
    op.drop_column("sessions", "replaced_by_id")
    op.execute(
        f"UPDATE auth_audit_log SET event_type = 'session_revoked' "  # noqa: S608 - constant values only
        f"WHERE event_type = '{_NEW_VALUE}'"
    )
    op.drop_constraint(op.f(_AUDIT_CHECK), "auth_audit_log", type_="check")
    op.create_check_constraint(
        op.f(_AUDIT_CHECK), "auth_audit_log", _event_type_check(_AUDIT_VALUES)
    )
