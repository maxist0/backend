"""add custom roles: org_role_permissions, org_role_changes, unique role names

Roadmap M1.2 slice 3 (documentation/organizations.md#custom-roles, ADR 0023).
The module `organizations` owns the tables.

`org_role_permissions` holds the permissions ticked for a custom role, never
their implications; `org_role_changes` is the history of every change of a
custom role and stays unchanged: `app_rw` loses `UPDATE`, `DELETE` and
`TRUNCATE` on it. Both belong to one organization's inside and get the
row-level security policy of `org_roles`.

`uq_org_roles_org_id_lower_name` makes role names unique per organization
regardless of case among the roles that are not deleted. The four default
rows of each organization (`Owner`, `Admin`, `Member`, `Guest`) count too,
so a custom role cannot take a default role's name; existing data has no
two roles of one organization with the same name.

`org_role_permission_names()` returns the distinct stored names across every
organization for the startup report of names the registry no longer knows.
Row-level security would hide them from `app_rw`, so the function runs with
its owner's rights (`SECURITY DEFINER`, owner `app_owner`, who bypasses the
policies) and returns nothing but the names. Its `search_path` is fixed and
the table name qualified, so no object a caller creates can stand in; only
`app_rw` may execute it.

The index on `org_roles` takes a SHARE lock on the small table; every lock
wait gives up after 5 s. The downgrade drops the function, the index and both
tables with their rows: every custom role then holds nothing, and the history
is gone.

Revision ID: 003b23b151c8
Revises: 385cfe40d0f8
Create Date: 2026-12-19 12:02:48.544855+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "003b23b151c8"
down_revision: str | Sequence[str] | None = "385cfe40d0f8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ISOLATED_TABLES = ("org_role_permissions", "org_role_changes")
_ORG_MATCH = "org_id = NULLIF(current_setting('app.org_id', true), '')::uuid"
_NAMES_FUNCTION = "org_role_permission_names()"


def upgrade() -> None:
    """Create the custom-role tables, their policies, the index and the function."""
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        "org_role_permissions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("org_id", sa.Uuid(), nullable=False),
        sa.Column("role_id", sa.Uuid(), nullable=False),
        sa.Column("permission", sa.String(length=128), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["org_id"],
            ["organizations.id"],
            name=op.f("fk_org_role_permissions_org_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["role_id"],
            ["org_roles.id"],
            name=op.f("fk_org_role_permissions_role_id_org_roles"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_org_role_permissions")),
    )
    op.create_index(
        op.f("ix_org_role_permissions_org_id"),
        "org_role_permissions",
        ["org_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_org_role_permissions_permission"),
        "org_role_permissions",
        ["permission"],
        unique=False,
    )
    op.create_index(
        "uq_org_role_permissions_role_id_permission",
        "org_role_permissions",
        ["role_id", "permission"],
        unique=True,
    )
    op.create_table(
        "org_role_changes",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("org_id", sa.Uuid(), nullable=False),
        sa.Column("role_id", sa.Uuid(), nullable=False),
        sa.Column(
            "action",
            sa.Enum(
                "created",
                "updated",
                "deleted",
                name="rolechangeaction",
                native_enum=False,
                create_constraint=True,
                length=16,
            ),
            nullable=False,
        ),
        sa.Column("changed_by", sa.Uuid(), nullable=False),
        sa.Column("diff", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("reason", sa.String(length=500), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["org_id"],
            ["organizations.id"],
            name=op.f("fk_org_role_changes_org_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["role_id"],
            ["org_roles.id"],
            name=op.f("fk_org_role_changes_role_id_org_roles"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_org_role_changes")),
    )
    op.create_index(
        op.f("ix_org_role_changes_org_id"), "org_role_changes", ["org_id"], unique=False
    )
    op.create_index(
        "ix_org_role_changes_role_id_id",
        "org_role_changes",
        ["role_id", "id"],
        unique=False,
    )
    op.create_index(
        "uq_org_roles_org_id_lower_name",
        "org_roles",
        ["org_id", sa.literal_column("lower(name)")],
        unique=True,
        postgresql_where=sa.text("deleted_at IS NULL"),
    )
    for table in _ISOLATED_TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY {table}_org_isolation ON {table} "
            f"USING ({_ORG_MATCH}) WITH CHECK ({_ORG_MATCH})"
        )
    op.execute("REVOKE UPDATE, DELETE, TRUNCATE ON org_role_changes FROM app_rw")
    op.execute(
        "CREATE FUNCTION org_role_permission_names() RETURNS SETOF text "
        "LANGUAGE sql STABLE SECURITY DEFINER "
        "SET search_path = pg_catalog, pg_temp "
        "AS $$ SELECT DISTINCT permission::text "
        "FROM public.org_role_permissions $$"
    )
    op.execute(f"REVOKE ALL ON FUNCTION {_NAMES_FUNCTION} FROM PUBLIC")
    op.execute(f"GRANT EXECUTE ON FUNCTION {_NAMES_FUNCTION} TO app_rw")


def downgrade() -> None:
    """Drop the function, the name index and the custom-role tables with their rows."""
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(f"DROP FUNCTION {_NAMES_FUNCTION}")
    op.drop_index(
        "uq_org_roles_org_id_lower_name",
        table_name="org_roles",
        postgresql_where=sa.text("deleted_at IS NULL"),
    )
    op.drop_index("ix_org_role_changes_role_id_id", table_name="org_role_changes")
    op.drop_index(op.f("ix_org_role_changes_org_id"), table_name="org_role_changes")
    op.drop_table("org_role_changes")
    op.drop_index(
        "uq_org_role_permissions_role_id_permission", table_name="org_role_permissions"
    )
    op.drop_index(
        op.f("ix_org_role_permissions_permission"), table_name="org_role_permissions"
    )
    op.drop_index(
        op.f("ix_org_role_permissions_org_id"), table_name="org_role_permissions"
    )
    op.drop_table("org_role_permissions")
