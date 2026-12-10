"""The application role `app_rw`: data access only, bounded statements.

The roles come from `dev/postgres-init/10-roles.sql`, the grants from the
revision `grant_app_roles` (documentation/database.md#roles).
"""

import uuid

import pytest
from sqlalchemy import Engine, text
from sqlalchemy.exc import ProgrammingError


def test_the_app_role_cannot_change_the_schema(rw_engine: Engine) -> None:
    with (
        rw_engine.connect() as conn,
        pytest.raises(ProgrammingError, match="permission"),
    ):
        conn.execute(text("CREATE TABLE app_rw_probe (id int)"))


@pytest.mark.parametrize(
    "statement",
    [
        "TRUNCATE users",
        "ALTER TABLE users ADD COLUMN probe int",
        "UPDATE alembic_version SET version_num = version_num",
    ],
    ids=["truncate", "alter", "revision"],
)
def test_the_app_role_is_refused(rw_engine: Engine, statement: str) -> None:
    with rw_engine.connect() as conn, pytest.raises(ProgrammingError):
        conn.execute(text(statement))


def test_the_app_role_reads_the_revision(rw_engine: Engine) -> None:
    """`/health/startup` compares it with the migration scripts."""
    with rw_engine.connect() as conn:
        assert conn.execute(text("SELECT version_num FROM alembic_version")).scalar()


def test_a_table_of_a_later_migration_needs_no_grant(
    sync_engine: Engine, rw_engine: Engine
) -> None:
    """The owner's default privileges cover every table it creates."""
    table = f"probe_{uuid.uuid4().hex[:8]}"
    with sync_engine.begin() as owner:
        owner.execute(text(f"CREATE TABLE {table} (id int)"))
    try:
        with rw_engine.begin() as app:
            app.execute(text(f"INSERT INTO {table} VALUES (1)"))
            app.execute(text(f"UPDATE {table} SET id = 2"))
            assert app.execute(text(f"SELECT id FROM {table}")).scalar() == 2
            app.execute(text(f"DELETE FROM {table}"))
    finally:
        with sync_engine.begin() as owner:
            owner.execute(text(f"DROP TABLE {table}"))


def test_the_app_role_has_statement_bounds(rw_engine: Engine) -> None:
    """A stuck query or an open transaction cannot hold a connection for long."""
    with rw_engine.connect() as conn:
        statement = conn.execute(text("SHOW statement_timeout")).scalar()
        idle = conn.execute(text("SHOW idle_in_transaction_session_timeout")).scalar()

    assert (statement, idle) == ("30s", "1min")
