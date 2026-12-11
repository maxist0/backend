"""`db` commands: create the roles, migrate, check, or set up a database at once.

The roles and why they exist: documentation/database.md#roles; the commands:
documentation/database.md#the-db-commands. The connection comes from
`database_settings()`, so these commands need no application secrets. The
superuser is never configured: `--superuser NAME`, with its password from
libpq (`PGPASSWORD`, `~/.pgpass`) or a prompt.
"""

import argparse
import functools
import getpass
import sys
from collections.abc import Callable
from pathlib import Path

import psycopg
from alembic import command
from alembic.config import Config
from psycopg import sql
from psycopg.rows import TupleRow
from sqlalchemy.engine import URL
from sqlalchemy.exc import SQLAlchemyError

from app.core.config import (
    DATABASE_DRIVER,
    DB_PASSWORD_VARIABLES,
    ConfigurationError,
    DatabaseRole,
    DatabaseSettings,
    Environment,
    database_settings,
    environment_from_os,
)
from app.core.health import migration_scripts, schema_state

# Relative to the working directory, like `.env.local` and `alembic/`.
ALEMBIC_INI = Path("alembic.ini")
CONNECT_TIMEOUT_SECONDS = 10
# initdb creates it in every cluster. The superuser starts there, because the
# application's database may not exist yet.
MAINTENANCE_DATABASE = "postgres"
DEFAULT_SUPERUSER = "postgres"
# Where the public dev passwords (the role names) are allowed.
_DEV_ENVIRONMENTS = (Environment.DEV, Environment.UNITTEST)

# `ALTER ROLE ... SET` per role. A request or task must not hold a statement
# or an open transaction for long: it blocks a pooled connection and, with
# row locks, other requests.
ROLE_SETTINGS: dict[DatabaseRole, tuple[tuple[str, str], ...]] = {
    DatabaseRole.OWNER: (),
    DatabaseRole.APP: (
        ("statement_timeout", "30s"),
        ("idle_in_transaction_session_timeout", "60s"),
    ),
    DatabaseRole.READONLY: (
        ("statement_timeout", "60s"),
        ("default_transaction_read_only", "on"),
    ),
}

type Connection = psycopg.Connection[TupleRow]


def add_commands(group: argparse.ArgumentParser) -> None:
    """Add the commands of the `db` group."""
    commands = group.add_subparsers(dest="command", required=True)
    bootstrap_parser = commands.add_parser(
        "bootstrap",
        help="as a superuser: create the roles or set their passwords, create "
        "the database, hand it and the schema to app_owner",
    )
    migrate_parser = commands.add_parser(
        "migrate", help="as app_owner: apply the migrations (alembic upgrade)"
    )
    migrate_parser.add_argument(
        "--to", default="head", help="target revision (default: head)"
    )
    check_parser = commands.add_parser(
        "check",
        help="read only: logins, role settings, owners and the revision; "
        "exit code 1 when anything differs",
    )
    setup_parser = commands.add_parser("setup", help="bootstrap, then migrate to head")
    for parser in (bootstrap_parser, setup_parser):
        parser.add_argument(
            "--superuser",
            default=DEFAULT_SUPERUSER,
            help="superuser name (default: postgres); the password comes from "
            "PGPASSWORD or ~/.pgpass, else a prompt",
        )
    bootstrap_parser.set_defaults(run=_bootstrap)
    migrate_parser.set_defaults(run=_migrate)
    check_parser.set_defaults(run=_check)
    setup_parser.set_defaults(run=_setup)


def role_urls(settings: DatabaseSettings) -> dict[DatabaseRole, URL]:
    """Every role's URL.

    Raises:
        ConfigurationError: A role's password is empty.
    """
    return {role: settings.database_url(role) for role in DatabaseRole}


def _connect(url: URL) -> Connection:
    conninfo = url.set(drivername="postgresql").render_as_string(hide_password=False)
    return psycopg.connect(
        conninfo, autocommit=True, connect_timeout=CONNECT_TIMEOUT_SECONDS
    )


def _say(line: str) -> None:
    sys.stdout.write(f"{line}\n")


def _shown(url: URL) -> str:
    return url.render_as_string(hide_password=True)


def bootstrap(superuser: URL, settings: DatabaseSettings) -> None:
    """Create or update the roles, the database and the schema's owner.

    Runs again without harm: an existing role gets its password and settings
    set again, so a changed password variable rotates the password.

    Args:
        superuser: A superuser's URL; its database must exist (`postgres`).
        settings: Where the database is and the roles' passwords.

    Raises:
        ConfigurationError: A role's password is empty.
    """
    urls = role_urls(settings)
    with _connect(superuser) as conn:
        for role, url in urls.items():
            _ensure_role(conn, role, url.password or "")
        _ensure_database(conn, settings.DB_NAME)
    with _connect(superuser.set(database=settings.DB_NAME)) as conn:
        conn.execute(
            sql.SQL("ALTER SCHEMA public OWNER TO {}").format(
                sql.Identifier(DatabaseRole.OWNER)
            )
        )
        conn.execute(
            sql.SQL("GRANT USAGE ON SCHEMA public TO {}, {}").format(
                sql.Identifier(DatabaseRole.APP), sql.Identifier(DatabaseRole.READONLY)
            )
        )
    _say(f"OK schema public of {settings.DB_NAME}: owner {DatabaseRole.OWNER}")


def _ensure_role(conn: Connection, role: DatabaseRole, password: str) -> None:
    name = sql.Identifier(role)
    exists = conn.execute(
        "SELECT 1 FROM pg_roles WHERE rolname = %s", (role.value,)
    ).fetchone()
    if exists is None:
        conn.execute(sql.SQL("CREATE ROLE {}").format(name))
    # libpq hashes the password (PQencryptPasswordConn), so only the SCRAM
    # verifier reaches the server and a DDL statement log never holds it.
    verifier = conn.pgconn.encrypt_password(
        password.encode(), role.value.encode(), b"scram-sha-256"
    )
    conn.execute(
        sql.SQL(
            "ALTER ROLE {} WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE "
            "NOBYPASSRLS PASSWORD {}"
        ).format(name, sql.Literal(verifier.decode()))
    )
    for key, value in ROLE_SETTINGS[role]:
        conn.execute(
            sql.SQL("ALTER ROLE {} SET {} = {}").format(
                name, sql.Identifier(key), sql.Literal(value)
            )
        )
    _say(f"OK role {role} {'created' if exists is None else 'updated'}")


def _ensure_database(conn: Connection, database: str) -> None:
    name = sql.Identifier(database)
    owner = sql.Identifier(DatabaseRole.OWNER)
    exists = conn.execute(
        "SELECT 1 FROM pg_database WHERE datname = %s", (database,)
    ).fetchone()
    if exists is None:
        conn.execute(sql.SQL("CREATE DATABASE {} OWNER {}").format(name, owner))
    else:
        conn.execute(sql.SQL("ALTER DATABASE {} OWNER TO {}").format(name, owner))
    _say(
        f"OK database {database} {'created' if exists is None else 'exists'}, "
        f"owner {DatabaseRole.OWNER}"
    )


def migrate(revision: str = "head") -> None:
    """Apply the migrations up to `revision` as the owner, like `alembic upgrade`.

    Raises:
        ConfigurationError: `alembic.ini` is not in the working directory.
    """
    if not ALEMBIC_INI.is_file():
        raise ConfigurationError(
            f"{ALEMBIC_INI} is not in the working directory; run the CLI from backend/"
        )
    command.upgrade(Config(str(ALEMBIC_INI)), revision)
    _say(f"OK migrated to {revision}")


def check(settings: DatabaseSettings) -> bool:
    """Compare the database with what `bootstrap` and `migrate` set up.

    Reads only; logs in as each role, then inspects as the owner.

    Returns:
        Whether everything matches. Every result is printed.

    Raises:
        ConfigurationError: A role's password is empty.
    """
    results: list[tuple[bool, str]] = []
    owner_connects = False
    for role, url in role_urls(settings).items():
        try:
            with _connect(url):
                results.append((True, f"login {_shown(url)}"))
        except psycopg.OperationalError as exc:
            results.append((False, f"login {role}: {_one_line(exc)}"))
        else:
            owner_connects = owner_connects or role is DatabaseRole.OWNER
    if owner_connects:
        with _connect(settings.database_url(DatabaseRole.OWNER)) as conn:
            results.extend(_inspect(conn))
    for passed, line in results:
        _say(f"{'OK  ' if passed else 'FAIL'} {line}")
    return all(passed for passed, _ in results)


def _inspect(conn: Connection) -> list[tuple[bool, str]]:
    results: list[tuple[bool, str]] = []
    rows = conn.execute(
        "SELECT r.rolname, r.rolsuper OR r.rolbypassrls, "
        "coalesce(s.setconfig, '{}') FROM pg_roles r "
        "LEFT JOIN pg_db_role_setting s ON s.setrole = r.oid AND s.setdatabase = 0 "
        "WHERE r.rolname = ANY(%s)",
        ([role.value for role in DatabaseRole],),
    ).fetchall()
    # setconfig holds `name=value` strings, as ALTER ROLE ... SET stored them.
    settings: dict[str, tuple[bool, set[str]]] = {
        name: (bypasses, set(config)) for name, bypasses, config in rows
    }
    for role in DatabaseRole:
        bypasses, actual = settings[role.value]
        expected = [f"{key}={value}" for key, value in ROLE_SETTINGS[role]]
        missing = [entry for entry in expected if entry not in actual]
        if bypasses:
            results.append((False, f"role {role} is superuser or bypasses RLS"))
        elif missing:
            results.append((False, f"role {role} lacks {', '.join(missing)}"))
        else:
            results.append((True, f"role {role}"))

    # `readable` is NULL without the table: has_table_privilege fails on a
    # missing one.
    database_owner, schema_owner, rw_usage, ro_usage, readable = conn.execute(
        "SELECT pg_get_userbyid(d.datdba), pg_get_userbyid(n.nspowner), "
        "has_schema_privilege(%s, 'public', 'USAGE'), "
        "has_schema_privilege(%s, 'public', 'USAGE'), "
        "CASE WHEN to_regclass('public.alembic_version') IS NOT NULL THEN "
        "has_table_privilege(to_regclass('public.alembic_version'), 'SELECT') END "
        "FROM pg_database d, pg_namespace n "
        "WHERE d.datname = current_database() AND n.nspname = 'public'",
        (DatabaseRole.APP.value, DatabaseRole.READONLY.value),
    ).fetchone() or (None, None, False, False, None)
    owner = DatabaseRole.OWNER.value
    results.append((database_owner == owner, f"database owner {database_owner}"))
    results.append((schema_owner == owner, f"schema public owner {schema_owner}"))
    results.append(
        (
            bool(rw_usage and ro_usage),
            f"schema public usage for {DatabaseRole.APP} and {DatabaseRole.READONLY}",
        )
    )
    results.append(_foreign_objects(conn))

    if readable is False:
        results.append(
            (False, f"revision unreadable: {owner} may not read alembic_version")
        )
        return results
    applied: frozenset[str] = frozenset()
    if readable:
        applied = frozenset(
            str(row[0])
            for row in conn.execute("SELECT version_num FROM alembic_version")
        )
    scripts = migration_scripts()
    state = schema_state(applied, scripts)
    shown = ", ".join(sorted(applied)) or "none"
    head = ", ".join(sorted(scripts.heads))
    if state == "current":
        results.append((True, f"revision {shown} is the head"))
    elif state == "ahead":
        results.append((True, f"revision {shown} is newer than this code ({head})"))
    else:
        results.append((False, f"revision {shown}, head {head}: run `db migrate`"))
    return results


def _foreign_objects(conn: Connection) -> tuple[bool, str]:
    """Whether every table, sequence, view and function in `public` is the owner's.

    An object of another role is left from migrations that ran as that role
    (a superuser before the roles existed): the owner cannot change it, and
    the default privileges do not cover it.
    """
    rows = conn.execute(
        "SELECT pg_get_userbyid(owner), count(*) FROM ("
        "SELECT relowner AS owner FROM pg_class "
        "WHERE relnamespace = 'public'::regnamespace "
        "AND relkind IN ('r', 'p', 'S', 'v', 'm') "
        "UNION ALL SELECT proowner FROM pg_proc "
        "WHERE pronamespace = 'public'::regnamespace"
        ") objects WHERE owner <> %s::regrole GROUP BY 1 ORDER BY 1",
        (DatabaseRole.OWNER.value,),
    ).fetchall()
    if not rows:
        return True, f"objects in public owned by {DatabaseRole.OWNER}"
    others = ", ".join(f"{count} by {name}" for name, count in rows)
    return False, (
        f"objects in public owned by others ({others}): migrated as another "
        "role; recreate the database (documentation/database.md#revisions)"
    )


def _one_line(exc: Exception) -> str:
    return " ".join(str(exc).split())


def _reports_database_errors(
    run: Callable[[argparse.Namespace], int],
) -> Callable[[argparse.Namespace], int]:
    """Turn a database error into a message and exit code 1 instead of a traceback."""

    @functools.wraps(run)
    def guarded(args: argparse.Namespace) -> int:
        try:
            return run(args)
        except (psycopg.Error, SQLAlchemyError) as exc:
            sys.stderr.write(f"error: {type(exc).__name__}: {_one_line(exc)}\n")
            return 1

    return guarded


def refuse_public_passwords(settings: DatabaseSettings) -> None:
    """Outside dev and unittest, no role gets the template's public password."""
    if environment_from_os() in _DEV_ENVIRONMENTS:
        return
    public = [
        DB_PASSWORD_VARIABLES[role]
        for role, url in role_urls(settings).items()
        if url.password == role.value
    ]
    if public:
        raise ConfigurationError(
            f"{', '.join(public)}: the public dev password (the role name); "
            "set a strong one"
        )


def superuser_url(name: str, settings: DatabaseSettings) -> URL:
    """The superuser's URL on the maintenance database, with its password.

    libpq finds the password in `PGPASSWORD` or `~/.pgpass`; when the server
    asks for one and there is none, the CLI prompts on a terminal.
    """
    url = URL.create(
        DATABASE_DRIVER,
        username=name,
        host=settings.DB_HOST,
        port=settings.DB_PORT,
        database=MAINTENANCE_DATABASE,
    )
    try:
        with _connect(url):
            return url
    except psycopg.OperationalError as exc:
        if "password" not in str(exc) or not sys.stdin.isatty():
            raise
    return url.set(password=getpass.getpass(f"Password of {name}: "))


def _start_bootstrap(args: argparse.Namespace) -> DatabaseSettings:
    settings = database_settings()
    refuse_public_passwords(settings)
    superuser = superuser_url(args.superuser, settings)
    _say(f"{environment_from_os().value}: bootstrap as {_shown(superuser)}")
    bootstrap(superuser, settings)
    return settings


def _announce_migration(settings: DatabaseSettings) -> None:
    url = settings.database_url(DatabaseRole.OWNER)
    _say(f"{environment_from_os().value}: migrate as {_shown(url)}")


@_reports_database_errors
def _bootstrap(args: argparse.Namespace) -> int:
    _start_bootstrap(args)
    return 0


@_reports_database_errors
def _migrate(args: argparse.Namespace) -> int:
    _announce_migration(database_settings())
    migrate(args.to)
    return 0


@_reports_database_errors
def _check(_args: argparse.Namespace) -> int:
    _say(f"{environment_from_os().value}: check")
    return 0 if check(database_settings()) else 1


@_reports_database_errors
def _setup(args: argparse.Namespace) -> int:
    settings = _start_bootstrap(args)
    _announce_migration(settings)
    migrate()
    return 0
