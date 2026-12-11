"""add runtime flags and settings

The core tables of runtime flags, flag overrides and runtime settings
(documentation/runtime-config.md). A row exists only while a value differs
from the default its module declares, so the tables start empty and a new
flag needs no migration. `ix_runtime_flag_overrides_subject` serves the
account deletion, which removes a user's overrides.

New, empty tables: no lock on existing tables. The default privileges of
`grant_app_roles` give `app_rw` access. The downgrade drops the tables with
their rows; every flag and setting returns to its default.

Revision ID: 391827d7d636
Revises: c3d81f0b6a27
Create Date: 2026-12-11 12:00:00.000000+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "391827d7d636"
down_revision: str | Sequence[str] | None = "c3d81f0b6a27"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create `runtime_flags`, `runtime_flag_overrides` and `runtime_settings`."""
    op.create_table(
        "runtime_flags",
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("rollout_percent", sa.SmallInteger(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "rollout_percent BETWEEN 0 AND 100",
            name=op.f("ck_runtime_flags_rollout_percent_range"),
        ),
        sa.PrimaryKeyConstraint("name", name=op.f("pk_runtime_flags")),
    )
    op.create_table(
        "runtime_flag_overrides",
        sa.Column("flag", sa.String(length=128), nullable=False),
        sa.Column("subject_type", sa.String(length=16), nullable=False),
        sa.Column("subject_id", sa.Uuid(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "subject_type IN ('user', 'org')",
            name=op.f("ck_runtime_flag_overrides_subjecttype"),
        ),
        sa.PrimaryKeyConstraint(
            "flag",
            "subject_type",
            "subject_id",
            name=op.f("pk_runtime_flag_overrides"),
        ),
    )
    op.create_index(
        "ix_runtime_flag_overrides_subject",
        "runtime_flag_overrides",
        ["subject_type", "subject_id"],
        unique=False,
    )
    op.create_table(
        "runtime_settings",
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("value", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("name", name=op.f("pk_runtime_settings")),
    )


def downgrade() -> None:
    """Drop the three tables; every flag and setting returns to its default."""
    op.drop_table("runtime_settings")
    op.drop_index(
        "ix_runtime_flag_overrides_subject", table_name="runtime_flag_overrides"
    )
    op.drop_table("runtime_flag_overrides")
    op.drop_table("runtime_flags")
