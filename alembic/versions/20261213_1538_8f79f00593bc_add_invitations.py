"""add invitations

Roadmap M1.2 slice 2 (documentation/organizations.md#invitations, ADR 0023).
The module `organizations` owns the table.

`invitations` carries no row-level security, like `memberships`: it is read
by token and by address across organizations, and every query filters by
organization, token hash or address. Only the SHA-256 hash of the mailed
token is stored. The partial unique index allows one unended invitation per
address and organization. `app_rw` keeps `DELETE`: the cleanup removes rows
30 days after they stopped being usable.

The foreign keys to `users`, `organizations` and `org_roles` lock them
briefly (SHARE ROW EXCLUSIVE); every lock wait gives up after 5 s. The
downgrade drops the table with its rows: every open invitation is gone.

Revision ID: 8f79f00593bc
Revises: 5643424e95fc
Create Date: 2026-12-13 15:38:11.404006+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "8f79f00593bc"
down_revision: str | Sequence[str] | None = "5643424e95fc"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create `invitations` and its indexes."""
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        "invitations",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("org_id", sa.Uuid(), nullable=False),
        sa.Column("email", sa.String(length=255), nullable=False),
        sa.Column("role_id", sa.Uuid(), nullable=False),
        sa.Column("invited_by", sa.Uuid(), nullable=True),
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("ended_by", sa.Uuid(), nullable=True),
        sa.Column(
            "end_reason",
            sa.Enum(
                "accepted",
                "declined",
                "revoked",
                "superseded",
                name="invitationendreason",
                native_enum=False,
                create_constraint=True,
                length=16,
            ),
            nullable=True,
        ),
        sa.Column("accepted_user_id", sa.Uuid(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "(ended_at IS NULL) = (end_reason IS NULL)",
            name=op.f("ck_invitations_ended_with_reason"),
        ),
        sa.ForeignKeyConstraint(
            ["accepted_user_id"],
            ["users.id"],
            name=op.f("fk_invitations_accepted_user_id_users"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["invited_by"],
            ["users.id"],
            name=op.f("fk_invitations_invited_by_users"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["org_id"],
            ["organizations.id"],
            name=op.f("fk_invitations_org_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["role_id"],
            ["org_roles.id"],
            name=op.f("fk_invitations_role_id_org_roles"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_invitations")),
    )
    op.create_index(
        op.f("ix_invitations_accepted_user_id"),
        "invitations",
        ["accepted_user_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_invitations_email"), "invitations", ["email"], unique=False
    )
    op.create_index(
        op.f("ix_invitations_expires_at"), "invitations", ["expires_at"], unique=False
    )
    op.create_index(
        op.f("ix_invitations_invited_by"), "invitations", ["invited_by"], unique=False
    )
    op.create_index(
        "ix_invitations_org_id_id", "invitations", ["org_id", "id"], unique=False
    )
    op.create_index(
        op.f("ix_invitations_role_id"), "invitations", ["role_id"], unique=False
    )
    op.create_index(
        op.f("ix_invitations_token_hash"), "invitations", ["token_hash"], unique=False
    )
    op.create_index(
        "uq_invitations_org_id_email_open",
        "invitations",
        ["org_id", "email"],
        unique=True,
        postgresql_where="ended_at IS NULL",
    )


def downgrade() -> None:
    """Drop `invitations` with its rows."""
    op.drop_index(
        "uq_invitations_org_id_email_open",
        table_name="invitations",
        postgresql_where="ended_at IS NULL",
    )
    op.drop_index(op.f("ix_invitations_token_hash"), table_name="invitations")
    op.drop_index(op.f("ix_invitations_role_id"), table_name="invitations")
    op.drop_index("ix_invitations_org_id_id", table_name="invitations")
    op.drop_index(op.f("ix_invitations_invited_by"), table_name="invitations")
    op.drop_index(op.f("ix_invitations_expires_at"), table_name="invitations")
    op.drop_index(op.f("ix_invitations_email"), table_name="invitations")
    op.drop_index(op.f("ix_invitations_accepted_user_id"), table_name="invitations")
    op.drop_table("invitations")
