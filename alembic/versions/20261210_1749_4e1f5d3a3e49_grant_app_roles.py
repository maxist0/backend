"""grant the application roles access to the owner's tables

The roles `app_owner`, `app_rw` and `app_ro` come from
`dev/postgres-init/10-roles.sql` (a deployment creates them the same way);
this revision fails with "role ... does not exist" without them. Alembic
connects as the owner, so every table belongs to it. Default privileges make
each table a later revision creates readable and writable for `app_rw` and
readable for `app_ro`, without a GRANT in every revision; the grants below
cover the tables that exist already.

`app_rw` gets no TRUNCATE, no DDL, and only SELECT on `alembic_version`: the
API reads the revision for `/health/startup` but never changes it.

Revision ID: 4e1f5d3a3e49
Revises: 9aa625ed85af
Create Date: 2026-12-10 17:49:17.441486+00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "4e1f5d3a3e49"
down_revision: str | Sequence[str] | None = "9aa625ed85af"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE_RIGHTS_RW = "SELECT, INSERT, UPDATE, DELETE"
_SEQUENCE_RIGHTS_RW = "USAGE, SELECT"


def upgrade() -> None:
    """Grant on the existing tables and by default on every later one."""
    op.execute(
        "ALTER DEFAULT PRIVILEGES IN SCHEMA public "
        f"GRANT {_TABLE_RIGHTS_RW} ON TABLES TO app_rw"
    )
    op.execute(
        "ALTER DEFAULT PRIVILEGES IN SCHEMA public "
        f"GRANT {_SEQUENCE_RIGHTS_RW} ON SEQUENCES TO app_rw"
    )
    op.execute(
        "ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO app_ro"
    )
    op.execute(f"GRANT {_TABLE_RIGHTS_RW} ON ALL TABLES IN SCHEMA public TO app_rw")
    op.execute(
        f"GRANT {_SEQUENCE_RIGHTS_RW} ON ALL SEQUENCES IN SCHEMA public TO app_rw"
    )
    op.execute("GRANT SELECT ON ALL TABLES IN SCHEMA public TO app_ro")
    op.execute("REVOKE INSERT, UPDATE, DELETE ON alembic_version FROM app_rw")


def downgrade() -> None:
    """Revoke every grant and default privilege of this revision."""
    op.execute(
        "ALTER DEFAULT PRIVILEGES IN SCHEMA public "
        f"REVOKE {_TABLE_RIGHTS_RW} ON TABLES FROM app_rw"
    )
    op.execute(
        "ALTER DEFAULT PRIVILEGES IN SCHEMA public "
        f"REVOKE {_SEQUENCE_RIGHTS_RW} ON SEQUENCES FROM app_rw"
    )
    op.execute(
        "ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE SELECT ON TABLES FROM app_ro"
    )
    op.execute(f"REVOKE {_TABLE_RIGHTS_RW} ON ALL TABLES IN SCHEMA public FROM app_rw")
    op.execute(
        f"REVOKE {_SEQUENCE_RIGHTS_RW} ON ALL SEQUENCES IN SCHEMA public FROM app_rw"
    )
    op.execute("REVOKE SELECT ON ALL TABLES IN SCHEMA public FROM app_ro")
