"""add groups: org_groups, org_group_members, role assignments to groups

Roadmap M1.2 slice 4 (documentation/organizations.md#groups, ADR 0023). The
module `organizations` owns the tables.

`org_groups` holds an organization's groups (soft deleted); a name is unique
per organization regardless of case among the groups that are not deleted.
`org_group_members` says which member belongs to which group for which time
range; like memberships and role assignments it is the history, so `app_rw`
loses `DELETE` and `TRUNCATE` on both tables. Both belong to one
organization's inside and get the row-level security policy of `org_roles`.

`org_role_assignments.principal_type` gains the value `group` (value enums,
ADR 0012): the new CHECK constraint is added `NOT VALID` under a short lock
and validated in its own transaction (`autocommit_block`), which scans the
table under SHARE UPDATE EXCLUSIVE only, as revision `9aa625ed85af` does.
Every lock wait gives up after 5 s.

The downgrade works in the application's lock order: it drops the group
tables with their rows, deletes the role assignments to groups (their
history is gone) and restores the old constraint.

Revision ID: a279fa6b3df4
Revises: 003b23b151c8
Create Date: 2026-12-19 12:03:10.000000+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "a279fa6b3df4"
down_revision: str | Sequence[str] | None = "003b23b151c8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ISOLATED_TABLES = ("org_groups", "org_group_members")
_ORG_MATCH = "org_id = NULLIF(current_setting('app.org_id', true), '')::uuid"
# Used through op.f(): the final name, which the naming convention would
# otherwise prefix a second time.
_PRINCIPAL_CHECK = "ck_org_role_assignments_principaltype"


def _principal_check(*values: str) -> str:
    return "principal_type IN (" + ", ".join(f"'{value}'" for value in values) + ")"


def upgrade() -> None:
    """Create the group tables and their policies; allow group principals."""
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        "org_groups",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("org_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column("description", sa.String(length=500), nullable=True),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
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
        sa.ForeignKeyConstraint(
            ["org_id"],
            ["organizations.id"],
            name=op.f("fk_org_groups_org_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_org_groups")),
    )
    op.create_index(
        "ix_org_groups_org_id_id", "org_groups", ["org_id", "id"], unique=False
    )
    op.create_index(
        "uq_org_groups_org_id_lower_name",
        "org_groups",
        ["org_id", sa.literal_column("lower(name)")],
        unique=True,
        postgresql_where=sa.text("deleted_at IS NULL"),
    )
    op.create_table(
        "org_group_members",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("org_id", sa.Uuid(), nullable=False),
        sa.Column("group_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("valid", postgresql.TSTZRANGE(), nullable=False),
        sa.Column("added_by", sa.Uuid(), nullable=True),
        sa.Column("removed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("removed_by", sa.Uuid(), nullable=True),
        sa.Column("remove_reason", sa.String(length=500), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "NOT lower_inf(valid)", name=op.f("ck_org_group_members_valid_has_start")
        ),
        sa.ForeignKeyConstraint(
            ["group_id"],
            ["org_groups.id"],
            name=op.f("fk_org_group_members_group_id_org_groups"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["org_id"],
            ["organizations.id"],
            name=op.f("fk_org_group_members_org_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_org_group_members_user_id_users"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_org_group_members")),
    )
    op.create_index(
        "ix_org_group_members_group_id_id",
        "org_group_members",
        ["group_id", "id"],
        unique=False,
    )
    op.create_index(
        "ix_org_group_members_org_id_user_id",
        "org_group_members",
        ["org_id", "user_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_org_group_members_user_id"),
        "org_group_members",
        ["user_id"],
        unique=False,
    )
    for table in _ISOLATED_TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY {table}_org_isolation ON {table} "
            f"USING ({_ORG_MATCH}) WITH CHECK ({_ORG_MATCH})"
        )
    op.execute("REVOKE DELETE, TRUNCATE ON org_groups, org_group_members FROM app_rw")
    op.drop_constraint(op.f(_PRINCIPAL_CHECK), "org_role_assignments", type_="check")
    op.create_check_constraint(
        op.f(_PRINCIPAL_CHECK),
        "org_role_assignments",
        _principal_check("user", "group"),
        postgresql_not_valid=True,
    )
    with op.get_context().autocommit_block():
        op.execute(
            f"ALTER TABLE org_role_assignments VALIDATE CONSTRAINT {_PRINCIPAL_CHECK}"
        )


def downgrade() -> None:
    """Drop the group tables, the assignments to groups and the new value."""
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_index(op.f("ix_org_group_members_user_id"), table_name="org_group_members")
    op.drop_index("ix_org_group_members_org_id_user_id", table_name="org_group_members")
    op.drop_index("ix_org_group_members_group_id_id", table_name="org_group_members")
    op.drop_table("org_group_members")
    op.drop_index(
        "uq_org_groups_org_id_lower_name",
        table_name="org_groups",
        postgresql_where=sa.text("deleted_at IS NULL"),
    )
    op.drop_index("ix_org_groups_org_id_id", table_name="org_groups")
    op.drop_table("org_groups")
    op.execute("DELETE FROM org_role_assignments WHERE principal_type = 'group'")
    op.drop_constraint(op.f(_PRINCIPAL_CHECK), "org_role_assignments", type_="check")
    op.create_check_constraint(
        op.f(_PRINCIPAL_CHECK), "org_role_assignments", _principal_check("user")
    )
