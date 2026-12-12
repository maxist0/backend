"""The migrations create exactly the models' schema, with names, and round-trip.

`upgrade head`, `downgrade base` and `upgrade head` again run in a throwaway
database of the session's container, so the shared test schema is never
downgraded. `alembic check` compares the result with the models; it cannot
see the values of a CHECK constraint, so the enum checks are compared with
the models here. Everything is derived from `Base.metadata`, so a new
module's tables are covered without an edit here. Alembic gets a `Config`
without an ini file: the ini's logging setup would disable the loggers other
tests assert on. pytest-alembic adds its step-by-step checks on the same
scratch databases.
"""

import re
import threading
import uuid
from collections.abc import Iterator

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory

# pytest-alembic's built-in checks, collected here with the fixtures below:
# one head; every revision upgrades on its own; the models match the
# migrated schema; every revision downgrades step by step to base and back.
# Its experimental `test_downgrade_leaves_no_trace` cannot run here: it holds
# one transaction around all revisions, and a revision with an
# `autocommit_block()` must commit; the catalog comparison below replaces it.
from pytest_alembic.tests import (  # noqa: F401 - collected as tests of this module
    test_model_definitions_match_ddl,
    test_single_head_revision,
    test_up_down_consistency,
    test_upgrade,
)
from sqlalchemy import Engine, Enum, create_engine, text
from sqlalchemy.exc import OperationalError

import app.modules  # noqa: F401 - registers every module's tables on Base.metadata
from app.core import Base
from app.core.config import DatabaseRole, database_settings
from app.core.database import MIGRATION_LOCK_KEY, NAMING_CONVENTION
from tests.helpers import BACKEND_DIR

# A value in PostgreSQL's rendering of `col IN (...)` on a varchar column.
# PostgreSQL shows `IN (...)` as `= ANY (ARRAY[...::character varying])`, and
# an enum with one value as `= '...'::text`.
_CHECK_VALUE = re.compile(r"'((?:[^']|'')*)'::(?:character varying|text)")
_PREFIX_BY_CONSTRAINT_TYPE = {"p": "pk_", "f": "fk_", "u": "uq_", "c": "ck_"}


def _alembic_config() -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    return cfg


@pytest.fixture
def scratch_db(
    superuser_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Engine]:
    """An empty database owned by `app_owner`; Alembic migrates it as the owner.

    The engine connects as the owner too. The application roles exist
    cluster-wide, so the grant revision finds them.
    """
    name = f"migration_{uuid.uuid4().hex[:12]}"
    with superuser_engine.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}" OWNER app_owner'))
    monkeypatch.setenv("DB_NAME", name)
    engine = create_engine(database_settings().database_url(DatabaseRole.OWNER))
    try:
        yield engine
    finally:
        engine.dispose()
        with superuser_engine.connect() as conn:
            conn.execute(text(f'DROP DATABASE "{name}" WITH (FORCE)'))


@pytest.fixture
def alembic_config() -> Config:
    """pytest-alembic's configuration: the scripts, without the ini file."""
    return _alembic_config()


@pytest.fixture
def alembic_engine(scratch_db: Engine) -> Engine:
    """pytest-alembic's database, a fresh scratch database per test.

    `alembic/env.py` opens its own connection from `DB_NAME`, which
    `scratch_db` points at the same database.
    """
    return scratch_db


def _public_tables(engine: Engine) -> set[str]:
    with engine.connect() as conn:
        return set(
            conn.execute(
                text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
            ).scalars()
        )


def _public_types(engine: Engine) -> set[str]:
    """Enum, domain and range types; table row types are not counted."""
    with engine.connect() as conn:
        return set(
            conn.execute(
                text(
                    "SELECT t.typname FROM pg_type t "
                    "JOIN pg_namespace n ON n.oid = t.typnamespace "
                    "WHERE n.nspname = 'public' AND t.typtype IN ('e', 'd', 'r')"
                )
            ).scalars()
        )


def test_round_trip_leaves_nothing_behind_and_matches_the_models(
    scratch_db: Engine,
) -> None:
    cfg = _alembic_config()

    command.upgrade(cfg, "head")
    command.check(cfg)
    assert _public_tables(scratch_db) == {*Base.metadata.tables, "alembic_version"}

    command.downgrade(cfg, "base")
    assert _public_tables(scratch_db) == {"alembic_version"}
    assert _public_types(scratch_db) == set()

    command.upgrade(cfg, "head")
    command.check(cfg)


# What a revision can change, read from the catalog: relations with their
# privileges, columns, constraints with their definitions, indexes, triggers,
# functions, types, default privileges and extensions. Not compared: column
# positions (a re-added column moves to the end) and Alembic's own
# alembic_version, which the first upgrade creates and no downgrade drops.
_SCHEMA_QUERIES = (
    (
        # No ACL means the owner's default privileges; a GRANT and its REVOKE
        # leave them written out. acldefault() makes both read the same.
        "SELECT 'relation', c.relname, c.relkind::text, coalesce(c.relacl,"
        " acldefault((CASE c.relkind WHEN 'S' THEN 's' ELSE 'r' END)::\"char\","
        " c.relowner))::text"
        " FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace"
        " WHERE n.nspname = 'public'"
    ),
    (
        "SELECT 'column', c.relname, a.attname,"
        " format_type(a.atttypid, a.atttypmod) || ' notnull=' || a.attnotnull"
        " || ' default=' || coalesce(pg_get_expr(d.adbin, d.adrelid), '')"
        " FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid"
        " JOIN pg_namespace n ON n.oid = c.relnamespace"
        " LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum"
        " WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p', 'v', 'm')"
        " AND a.attnum > 0 AND NOT a.attisdropped"
    ),
    (
        "SELECT 'constraint', conrelid::regclass::text, conname,"
        " pg_get_constraintdef(oid)"
        " FROM pg_constraint WHERE connamespace = 'public'::regnamespace"
    ),
    (
        "SELECT 'index', indexrelid::regclass::text, '', pg_get_indexdef(indexrelid)"
        " FROM pg_index i JOIN pg_class c ON c.oid = i.indrelid"
        " WHERE c.relnamespace = 'public'::regnamespace"
    ),
    (
        "SELECT 'trigger', tgrelid::regclass::text, tgname, pg_get_triggerdef(oid)"
        " FROM pg_trigger WHERE NOT tgisinternal"
    ),
    (
        "SELECT 'function', p.proname, pg_get_function_identity_arguments(p.oid),"
        " p.prosrc || coalesce(p.proacl, acldefault('f'::\"char\", p.proowner))::text"
        " FROM pg_proc p WHERE p.pronamespace = 'public'::regnamespace"
    ),
    (
        "SELECT 'type', t.typname, t.typtype::text, ''"
        " FROM pg_type t WHERE t.typnamespace = 'public'::regnamespace"
        " AND t.typtype IN ('e', 'd', 'r')"
    ),
    (
        "SELECT 'default privileges', defaclrole::regrole::text, defaclobjtype::text,"
        " defaclacl::text FROM pg_default_acl"
    ),
    "SELECT 'extension', extname, extversion, '' FROM pg_extension",
)


def _schema(engine: Engine) -> set[tuple[str, ...]]:
    with engine.connect() as conn:
        return {
            tuple(row)
            for query in _SCHEMA_QUERIES
            for row in conn.execute(text(query))
            if not str(row[1]).startswith("alembic_version")
        }


def test_every_downgrade_restores_the_schema_before_its_upgrade(
    scratch_db: Engine,
) -> None:
    """Each revision, upgraded and downgraded once, leaves the catalog unchanged.

    Revision by revision, with the commits the revisions make (an
    `autocommit_block()` needs them), on a scratch database.
    """
    cfg = _alembic_config()
    revisions = [
        script.revision
        for script in reversed(list(ScriptDirectory.from_config(cfg).walk_revisions()))
    ]
    previous = "base"
    for revision in revisions:
        before = _schema(scratch_db)

        command.upgrade(cfg, revision)
        command.downgrade(cfg, previous)

        assert _schema(scratch_db) == before, f"the downgrade of {revision}"
        command.upgrade(cfg, revision)
        previous = revision


def _enum_columns() -> list[tuple[str, str, Enum]]:
    """`(table, column, type)` of every non-native enum column of the models."""
    return [
        (table.name, column.name, column.type)
        for table in Base.metadata.sorted_tables
        for column in table.columns
        if isinstance(column.type, Enum) and not column.type.native_enum
    ]


def test_models_store_enums_without_native_types() -> None:
    """Every enum column uses `value_enum`: VARCHAR plus a CHECK, no PG enum."""
    native = [
        f"{table.name}.{column.name}"
        for table in Base.metadata.sorted_tables
        for column in table.columns
        if isinstance(column.type, Enum) and column.type.native_enum
    ]

    assert native == []
    assert _enum_columns()


@pytest.mark.parametrize(
    ("table", "column", "enum_type"),
    _enum_columns(),
    ids=[f"{table}.{column}" for table, column, _ in _enum_columns()],
)
def test_enum_check_constraints_hold_the_model_values(
    sync_engine: Engine, table: str, column: str, enum_type: Enum
) -> None:
    """A value added to a Python enum needs a migration of its CHECK."""
    name = NAMING_CONVENTION["ck"] % {
        "table_name": table,
        "constraint_name": enum_type.name,
    }
    with sync_engine.connect() as conn:
        definition = conn.execute(
            text(
                "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                "WHERE conname = :name AND conrelid = CAST(:table AS regclass)"
            ),
            {"name": name, "table": table},
        ).scalar_one()

    assert f"({column})::text" in definition
    stored = {value.replace("''", "'") for value in _CHECK_VALUE.findall(definition)}
    assert stored == set(enum_type.enums)


def test_constraint_names_follow_the_naming_convention(sync_engine: Engine) -> None:
    with sync_engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT c.conname, c.contype FROM pg_constraint c "
                "JOIN pg_class r ON r.oid = c.conrelid "
                "JOIN pg_namespace n ON n.oid = r.relnamespace "
                "WHERE n.nspname = 'public' AND r.relname <> 'alembic_version' "
                "AND c.contype IN ('p', 'f', 'u', 'c')"
            )
        ).all()

    misnamed = [
        name
        for name, contype in rows
        if not name.startswith(_PREFIX_BY_CONSTRAINT_TYPE[contype])
    ]
    assert rows
    assert misnamed == []


_FORCED_USER = "00000000-0000-7000-8000-000000000001"
_FREE_USER = "00000000-0000-7000-8000-000000000002"


def _user_flags(engine: Engine, sql: str) -> dict[str, bool]:
    with engine.connect() as conn:
        return {str(row[0]): row[1] for row in conn.execute(text(sql))}


def test_the_forced_password_change_moves_to_users_and_back(
    scratch_db: Engine,
) -> None:
    """`password_credentials.must_change` <-> `users.password_change_required`."""
    cfg = _alembic_config()
    command.upgrade(cfg, "a575b88f3e52")
    with scratch_db.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO users (id, username, email, is_active, "
                "is_email_verified, is_locked, failed_login_attempts) VALUES "
                "(:forced, 'forced', 'f@example.com', true, false, false, 0), "
                "(:free, 'free', 'g@example.com', true, false, false, 0)"
            ),
            {"forced": _FORCED_USER, "free": _FREE_USER},
        )
        conn.execute(
            text(
                "INSERT INTO password_credentials (id, user_id, password_hash, "
                "must_change) VALUES (gen_random_uuid(), :forced, 'h', true), "
                "(gen_random_uuid(), :free, 'h', false)"
            ),
            {"forced": _FORCED_USER, "free": _FREE_USER},
        )

    command.upgrade(cfg, "668c82d91fef")
    assert _user_flags(
        scratch_db, "SELECT id, password_change_required FROM users"
    ) == {_FORCED_USER: True, _FREE_USER: False}

    command.downgrade(cfg, "a575b88f3e52")
    assert _user_flags(
        scratch_db, "SELECT user_id, must_change FROM password_credentials"
    ) == {_FORCED_USER: True, _FREE_USER: False}


def test_a_superseded_session_is_rotated_again_after_the_downgrade(
    scratch_db: Engine,
) -> None:
    """Code before `9aa625ed85af` treats only `rotated` as reuse."""
    cfg = _alembic_config()
    command.upgrade(cfg, "9aa625ed85af")
    with scratch_db.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO users (id, username, email, is_active, "
                "is_email_verified, is_locked, failed_login_attempts) VALUES "
                "(:user, 'alice', 'a@example.com', true, false, false, 0)"
            ),
            {"user": _FORCED_USER},
        )
        conn.execute(
            text(
                "INSERT INTO sessions (id, user_id, token_hash, family_id, "
                "is_revoked, revoke_reason, expires_at, family_expires_at) VALUES "
                "(gen_random_uuid(), :user, 'h', gen_random_uuid(), true, "
                "'superseded', now(), now())"
            ),
            {"user": _FORCED_USER},
        )

    command.downgrade(cfg, "668c82d91fef")

    with scratch_db.connect() as conn:
        reason = conn.execute(text("SELECT revoke_reason FROM sessions")).scalar()
    assert reason == "rotated"


def test_each_revision_commits_and_a_lock_wait_gives_up(scratch_db: Engine) -> None:
    """A held lock stops the second revision after the timeout; the first stays.

    The migration connection sets `lock_timeout` (5 s), so this test waits
    that long once.
    """
    cfg = _alembic_config()
    command.upgrade(cfg, "a575b88f3e52")

    with scratch_db.connect() as blocker:
        blocker.execute(text("LOCK TABLE sessions IN ACCESS SHARE MODE"))
        with pytest.raises(Exception, match="lock timeout"):
            command.upgrade(cfg, "head")
        blocker.rollback()

    with scratch_db.connect() as conn:
        current = conn.execute(text("SELECT version_num FROM alembic_version")).scalar()
    assert current == "668c82d91fef"


def test_a_second_run_waits_for_the_first(sync_engine: Engine) -> None:
    """While one run holds the migration lock, another does not start.

    The shared test database is at head, so the waiting run finds nothing to
    do once the lock is free.
    """
    failures: list[BaseException] = []

    def migrate() -> None:
        try:
            command.upgrade(_alembic_config(), "head")
        except BaseException as exc:  # noqa: BLE001 - reported to the test thread
            failures.append(exc)

    with sync_engine.connect() as first_run:
        first_run.execute(
            text("SELECT pg_advisory_lock(:key)"), {"key": MIGRATION_LOCK_KEY}
        )
        second_run = threading.Thread(target=migrate)
        second_run.start()
        second_run.join(timeout=2)
        still_waiting = second_run.is_alive()
        first_run.execute(
            text("SELECT pg_advisory_unlock(:key)"), {"key": MIGRATION_LOCK_KEY}
        )
        first_run.commit()
    second_run.join(timeout=30)

    assert still_waiting
    assert not second_run.is_alive()
    assert failures == []


def test_lock_timeout_also_bounds_an_advisory_lock_wait(sync_engine: Engine) -> None:
    """Why alembic/env.py raises `lock_timeout` while it waits for the run lock."""
    with sync_engine.connect() as holder, sync_engine.connect() as waiter:
        holder.execute(text("SELECT pg_advisory_lock(:key)"), {"key": 4242})
        waiter.execute(text("SET lock_timeout = '100ms'"))
        with pytest.raises(OperationalError, match="lock timeout"):
            waiter.execute(text("SELECT pg_advisory_lock(:key)"), {"key": 4242})
        holder.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": 4242})
