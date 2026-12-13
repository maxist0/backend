"""add organizations, memberships, org_roles and org_role_assignments

Roadmap M1.2 slice 1 (documentation/organizations.md, ADR 0023). The module
`organizations` owns the four tables.

`organizations` and `memberships` carry no row-level security: they are the
index for lookups across organizations, and every query on them filters by
the user. `org_roles` and `org_role_assignments` belong to one
organization's inside: a policy lets a session see and write only the rows
of the organization it is bound to (`app.org_id`, set per transaction by
`bind_org`). `app_rw` is `NOBYPASSRLS`; the owner bypasses the policies, so
migrations and the test cleanup see every row. `NULLIF` turns the `''` that
`current_setting` returns after a transaction-local binding into NULL, which
matches no row.

Memberships and assignments are the history: `app_rw` loses `DELETE` and
`TRUNCATE` on them. The role columns are value enums (ADR 0012).

The foreign keys to `users` lock it briefly (SHARE ROW EXCLUSIVE); every
lock wait gives up after 5 s. The downgrade drops the tables with their
rows: every organization, membership and role is gone.

Revision ID: 5643424e95fc
Revises: 148ec454556e
Create Date: 2026-12-13 11:40:54.631002+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "5643424e95fc"
down_revision: str | Sequence[str] | None = "148ec454556e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Tables inside one organization, isolated by row-level security.
_ISOLATED_TABLES = ("org_roles", "org_role_assignments")
_ORG_MATCH = "org_id = NULLIF(current_setting('app.org_id', true), '')::uuid"


def upgrade() -> None:
    """Create the organization tables, their policies and the revokes."""
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        "organizations",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column("created_by", sa.Uuid(), nullable=False),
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
            "length(btrim(name)) > 0", name=op.f("ck_organizations_name_not_blank")
        ),
        sa.ForeignKeyConstraint(
            ["created_by"],
            ["users.id"],
            name=op.f("fk_organizations_created_by_users"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_organizations")),
    )
    op.create_index(
        op.f("ix_organizations_created_by"),
        "organizations",
        ["created_by"],
        unique=False,
    )
    op.create_table(
        "memberships",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("org_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("valid", postgresql.TSTZRANGE(), nullable=False),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("ended_by", sa.Uuid(), nullable=True),
        sa.Column("end_reason", sa.String(length=500), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "NOT lower_inf(valid)", name=op.f("ck_memberships_valid_has_start")
        ),
        sa.ForeignKeyConstraint(
            ["org_id"],
            ["organizations.id"],
            name=op.f("fk_memberships_org_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_memberships_user_id_users"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_memberships")),
    )
    op.create_index(
        "ix_memberships_org_id_id", "memberships", ["org_id", "id"], unique=False
    )
    op.create_index(
        "ix_memberships_user_id_id", "memberships", ["user_id", "id"], unique=False
    )
    op.create_table(
        "org_roles",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("org_id", sa.Uuid(), nullable=False),
        sa.Column(
            "builtin_key",
            sa.Enum(
                "owner",
                "admin",
                "member",
                "guest",
                name="orgrole",
                native_enum=False,
                create_constraint=True,
                length=16,
            ),
            nullable=True,
        ),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column("description", sa.String(length=500), nullable=True),
        sa.Column("max_holders", sa.Integer(), nullable=True),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "max_holders IS NULL OR max_holders > 0",
            name=op.f("ck_org_roles_max_holders_positive"),
        ),
        sa.ForeignKeyConstraint(
            ["org_id"],
            ["organizations.id"],
            name=op.f("fk_org_roles_org_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_org_roles")),
    )
    op.create_index(op.f("ix_org_roles_org_id"), "org_roles", ["org_id"], unique=False)
    op.create_index(
        "uq_org_roles_org_id_builtin_key",
        "org_roles",
        ["org_id", "builtin_key"],
        unique=True,
        postgresql_where="builtin_key IS NOT NULL",
    )
    op.create_table(
        "org_role_assignments",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("org_id", sa.Uuid(), nullable=False),
        sa.Column("role_id", sa.Uuid(), nullable=False),
        sa.Column(
            "principal_type",
            sa.Enum(
                "user",
                name="principaltype",
                native_enum=False,
                create_constraint=True,
                length=16,
            ),
            nullable=False,
        ),
        sa.Column("principal_id", sa.Uuid(), nullable=False),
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
            "NOT lower_inf(valid)", name=op.f("ck_org_role_assignments_valid_has_start")
        ),
        sa.ForeignKeyConstraint(
            ["org_id"],
            ["organizations.id"],
            name=op.f("fk_org_role_assignments_org_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["role_id"],
            ["org_roles.id"],
            name=op.f("fk_org_role_assignments_role_id_org_roles"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_org_role_assignments")),
    )
    op.create_index(
        "ix_org_role_assignments_principal",
        "org_role_assignments",
        ["org_id", "principal_type", "principal_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_org_role_assignments_role_id"),
        "org_role_assignments",
        ["role_id"],
        unique=False,
    )
    for table in _ISOLATED_TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY {table}_org_isolation ON {table} "
            f"USING ({_ORG_MATCH}) WITH CHECK ({_ORG_MATCH})"
        )
    op.execute(
        "REVOKE DELETE, TRUNCATE ON memberships, org_role_assignments FROM app_rw"
    )


def downgrade() -> None:
    """Drop the organization tables with their rows and policies."""
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_index(
        op.f("ix_org_role_assignments_role_id"), table_name="org_role_assignments"
    )
    op.drop_index(
        "ix_org_role_assignments_principal", table_name="org_role_assignments"
    )
    op.drop_table("org_role_assignments")
    op.drop_index(
        "uq_org_roles_org_id_builtin_key",
        table_name="org_roles",
        postgresql_where="builtin_key IS NOT NULL",
    )
    op.drop_index(op.f("ix_org_roles_org_id"), table_name="org_roles")
    op.drop_table("org_roles")
    op.drop_index("ix_memberships_user_id_id", table_name="memberships")
    op.drop_index("ix_memberships_org_id_id", table_name="memberships")
    op.drop_table("memberships")
    op.drop_index(op.f("ix_organizations_created_by"), table_name="organizations")
    op.drop_table("organizations")
