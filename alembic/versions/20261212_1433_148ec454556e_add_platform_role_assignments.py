"""add platform_role_assignments

Roadmap M1.1 (documentation/permissions.md, ADR 0022). A core table: one row
per platform role of a user for a time range `valid` (`tstzrange`, `[)`).
Rows are never deleted; revoking sets the revoke columns, so the table is
the history. `app_rw` therefore loses `DELETE` and `TRUNCATE` on it; the
default privileges of `grant_app_roles` give it the rest.

The role is a value enum (ADR 0012): a new role replaces the CHECK
constraint `ck_platform_role_assignments_platformrole`. No foreign key to
`users`: the core does not depend on a module's table.

A new table locks nothing the application uses, so the revision needs no
lock order. The downgrade drops the table with its rows: every platform
role and its history is gone.

Revision ID: 148ec454556e
Revises: ecf8e367073d
Create Date: 2026-12-12 14:33:54.268199+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "148ec454556e"
down_revision: str | Sequence[str] | None = "ecf8e367073d"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create `platform_role_assignments`; `app_rw` may not delete rows."""
    op.create_table(
        "platform_role_assignments",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column(
            "role",
            sa.Enum(
                "superadmin",
                "admin",
                "support",
                name="platformrole",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column("valid", postgresql.TSTZRANGE(), nullable=False),
        sa.Column("granted_by", sa.Uuid(), nullable=True),
        sa.Column("grant_reason", sa.String(length=500), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_by", sa.Uuid(), nullable=True),
        sa.Column("revoke_reason", sa.String(length=500), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "NOT lower_inf(valid)",
            name=op.f("ck_platform_role_assignments_valid_has_start"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_platform_role_assignments")),
    )
    op.create_index(
        "ix_platform_role_assignments_user_id_id",
        "platform_role_assignments",
        ["user_id", "id"],
        unique=False,
    )
    op.execute("REVOKE DELETE, TRUNCATE ON platform_role_assignments FROM app_rw")


def downgrade() -> None:
    """Drop `platform_role_assignments` with its rows."""
    op.drop_index(
        "ix_platform_role_assignments_user_id_id",
        table_name="platform_role_assignments",
    )
    op.drop_table("platform_role_assignments")
