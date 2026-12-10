"""Alembic environment for async migrations.

The database URL is `MIGRATION_DATABASE_URL` (the schema owner `app_owner`),
else `DATABASE_URL`; each from the environment variable, then `.env.local`
(with `ENVIRONMENT=dev` only), then the Docker secret in `/run/secrets`
(`migration_database_url` in app.core.config). The application settings are
not built here, so a migration job needs no application secrets.

A run holds the advisory lock `MIGRATION_LOCK_KEY` (app.core.database) from
start to end, so a second `migrate` started in parallel waits and then finds
nothing to do.

Run autogenerate:
    ENVIRONMENT=dev alembic revision --autogenerate -m "description"

Apply migrations:
    ENVIRONMENT=dev alembic upgrade head
    DATABASE_URL=postgresql+psycopg://... alembic upgrade head

The URL is normalised like the application's (`postgresql://` and
`postgres://` become `postgresql+psycopg://`; other drivers are refused).

Each revision runs in its own transaction, and a lock wait gives up after
`MIGRATION_LOCK_TIMEOUT`: a revision's ACCESS EXCLUSIVE locks are held
only until that revision commits, and a migration that queues behind a
long request fails fast (and can be retried) instead of blocking every
request that queues behind it in turn.

Downgrade one step:
    ENVIRONMENT=dev alembic downgrade -1
"""

import asyncio
import logging
import sys
from logging.config import fileConfig

from alembic import context
from sqlalchemy import pool, text
from sqlalchemy.engine import Connection, make_url
from sqlalchemy.ext.asyncio import create_async_engine

# Importing app.modules imports every registered module (MODULES), and with
# it each module's models, so the metadata holds all tables (autogenerate
# must never see an empty metadata). It reads no settings.
import app.modules  # noqa: F401  # pyright: ignore[reportUnusedImport] - registers every module's tables on Base.metadata
from app.core import Base
from app.core.config import ConfigurationError, migration_database_url
from app.core.database import MIGRATION_LOCK_KEY


class MigrationConfigError(RuntimeError):
    """The environment does not name a database to migrate."""


config = context.config

# fileConfig() disables every logger that exists when it runs. An in-process
# caller that must keep its loggers passes `Config()` without a file;
# `setup_logging` re-enables uvicorn's loggers.
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

logger = logging.getLogger("alembic.env")


def _database_url() -> tuple[str, str]:
    """Resolve the migration URL and name where it came from."""
    try:
        return migration_database_url()
    except (ConfigurationError, ValueError) as exc:
        # The messages name the variable or the scheme only, never the URL.
        raise MigrationConfigError(str(exc)) from None


_url, _url_source = _database_url()
# The source is logged so a shell with a global ENVIRONMENT=dev cannot
# silently migrate the .env.local database instead of the intended one.
logger.info(
    "Using %s (%s)",
    make_url(_url).render_as_string(hide_password=True),
    _url_source,
)

target_metadata = Base.metadata

# Passed to the server as a connection option, so it holds from the first
# statement of every revision.
MIGRATION_LOCK_TIMEOUT = "5s"
# How long a second run waits for the first one's advisory lock. lock_timeout
# covers advisory locks too, so the 5 s above would make it give up early.
MIGRATION_RUN_WAIT = "10min"


def run_migrations_offline() -> None:
    """Generate SQL scripts without a live connection."""
    context.configure(
        url=_url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
        compare_server_default=True,
        transaction_per_migration=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    """Run the migrations under the migration lock (sync side of `run_sync`).

    The session-level advisory lock outlives the per-revision commits; a
    second run waits for it and then finds nothing left to do.
    """
    connection.execute(text(f"SET lock_timeout = '{MIGRATION_RUN_WAIT}'"))
    connection.execute(
        text("SELECT pg_advisory_lock(:key)"), {"key": MIGRATION_LOCK_KEY}
    )
    connection.execute(text(f"SET lock_timeout = '{MIGRATION_LOCK_TIMEOUT}'"))
    connection.commit()
    try:
        _run_migrations(connection)
    finally:
        connection.rollback()
        connection.execute(
            text("SELECT pg_advisory_unlock(:key)"), {"key": MIGRATION_LOCK_KEY}
        )
        connection.commit()


def _run_migrations(connection: Connection) -> None:
    """Configure Alembic on the connection and apply the pending revisions."""
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        compare_type=True,
        compare_server_default=True,
        # One transaction per revision: one transaction for the whole run
        # held every revision's table locks until the end, and a refresh
        # (sessions, then users) deadlocked against it.
        transaction_per_migration=True,
    )
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    """Create an async engine and run migrations inside a sync wrapper."""
    connectable = create_async_engine(
        _url,
        poolclass=pool.NullPool,  # no pool needed for one-shot migration runs
        connect_args={"options": f"-c lock_timeout={MIGRATION_LOCK_TIMEOUT}"},
    )

    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)

    await connectable.dispose()


def run_migrations_online() -> None:
    """Run the migrations against the database."""
    # psycopg (async) cannot use Windows' default ProactorEventLoop.
    loop_factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    asyncio.run(run_async_migrations(), loop_factory=loop_factory)


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()

logger.info("Migration complete")
