"""Database engine, sessions, declarative `Base`, model mixins, `value_enum`.

Nothing is created at import time: documentation/database.md#engine-and-sessions.
"""

import asyncio
import enum
import sys
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Annotated

from fastapi import Depends, Request
from sqlalchemy import DateTime, Enum, MetaData, Uuid, event, func, select, text
from sqlalchemy.engine import URL, Connection
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import (
    DeclarativeBase,
    Mapped,
    Session,
    SessionTransaction,
    mapped_column,
)

from app.core.config import Settings
from app.core.logging import get_logger

__all__ = [
    "MIGRATION_LOCK_KEY",
    "NAMING_CONVENTION",
    "ORG_SETTING",
    "Base",
    "CreatedAt",
    "DbSession",
    "OrgBoundSession",
    "Timestamps",
    "UUIDPrimaryKey",
    "UnsupportedEventLoopError",
    "bind_org",
    "build_engine",
    "close_db",
    "create_session_factory",
    "database_now",
    "ensure_supported_event_loop",
    "get_db",
    "init_db",
    "utcnow",
    "value_enum",
]

logger = get_logger(__name__)

# The session-level advisory lock that Alembic holds while it migrates, so
# two `migrate` runs never overlap (alembic/env.py). Any fixed bigint works;
# this one spells "migrate" in ASCII.
MIGRATION_LOCK_KEY = 0x6D69_6772_6174_65


def utcnow() -> datetime:
    """Return the current time as a timezone-aware UTC `datetime`."""
    return datetime.now(UTC)


async def database_now(db: AsyncSession) -> datetime:
    """The database's `now()`: the start of the session's current transaction.

    Time ranges that queries compare with `now()` (role assignments,
    memberships) are written with this clock, not the application's: a
    host clock ahead of the database would make a fresh grant look
    scheduled to the next request.
    """
    return (await db.execute(select(func.now()))).scalar_one()


# SQLAlchemy's recipe
# (https://docs.sqlalchemy.org/en/21/core/constraints.html#configuring-constraint-naming-conventions):
# every constraint gets the same name in every database, so migrations can
# drop it by name and code can tell constraints apart (`constraint_name`).
# A CHECK constraint needs an explicit `name`; `value_enum` passes one.
NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    """Project-wide SQLAlchemy declarative base; every ORM model subclasses it."""

    metadata = MetaData(naming_convention=NAMING_CONVENTION)


class UUIDPrimaryKey:
    """Mixin: a UUIDv7 primary key `id`, generated in Python.

    The id reveals when its row was created; see
    documentation/database.md#model-conventions.
    """

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid, primary_key=True, default=uuid.uuid7, sort_order=-1
    )


class CreatedAt:
    """Mixin: `created_at`, set by the database and read back after the flush."""

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), sort_order=1
    )


class Timestamps(CreatedAt):
    """Mixin: `created_at` and `updated_at`, for rows that change.

    An `update()` statement sets `updated_at=func.now()` itself; see
    documentation/database.md#model-conventions.
    """

    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        # The application clock: a database-side value would leave the
        # attribute expired, and an async session cannot load it implicitly.
        onupdate=utcnow,
        sort_order=2,
    )


def _enum_values(enum_class: type[enum.Enum]) -> list[str]:
    return [str(member.value) for member in enum_class]


def value_enum(
    enum_class: type[enum.Enum], *, length: int = 64, name: str | None = None
) -> Enum:
    """Column type that stores a Python enum's values in a checked VARCHAR.

    A changed value needs a migration that autogenerate does not detect;
    see documentation/database.md#model-conventions.

    Args:
        enum_class: The Python enum; its values must be strings.
        length: The VARCHAR length; room for longer future values.
        name: The CHECK constraint's name part; defaults to the lower-case
            class name. Two columns of one enum in one table need distinct
            names.

    Returns:
        The SQLAlchemy type for `mapped_column`.
    """
    return Enum(
        enum_class,
        name=name or enum_class.__name__.lower(),
        native_enum=False,
        create_constraint=True,
        length=length,
        values_callable=_enum_values,
        validate_strings=True,
    )


class UnsupportedEventLoopError(RuntimeError):
    """The running event loop cannot drive the async database driver."""


def ensure_supported_event_loop() -> None:
    """Fail fast when psycopg cannot run on the current event loop.

    Must be called inside the running loop.

    Raises:
        UnsupportedEventLoopError: Windows' `ProactorEventLoop`; the message
            names the launchers that select a `SelectorEventLoop`.
    """
    # psycopg 3 does not support it:
    # https://www.psycopg.org/psycopg3/docs/advanced/async.html
    if sys.platform == "win32":
        loop = asyncio.get_running_loop()
        if isinstance(loop, asyncio.ProactorEventLoop):
            raise UnsupportedEventLoopError(
                "The database driver (psycopg) cannot run on Windows' "
                "ProactorEventLoop. Start the API with 'python run.py dev' or "
                "'fastapi dev' (or 'fastapi run --workers 2') and the worker "
                "with 'python -m app.worker'; they use a SelectorEventLoop."
            )


def build_engine(settings: Settings) -> AsyncEngine:
    """Create the async SQLAlchemy engine from `settings` (no I/O yet).

    Behind PgBouncer see documentation/database.md#engine-and-sessions.
    """
    url = settings.database_url()
    logger.info("db.engine_creating", url=url.render_as_string(hide_password=True))

    return create_async_engine(
        url,
        # Bounded connection setup (psycopg defaults to 130 s); applies to the
        # startup check and to every new pool connection.
        connect_args={"connect_timeout": settings.DB_CONNECT_TIMEOUT},
        pool_size=settings.DB_POOL_SIZE,
        max_overflow=settings.DB_MAX_OVERFLOW,
        pool_timeout=settings.DB_POOL_TIMEOUT,
        pool_recycle=settings.DB_POOL_RECYCLE,
        pool_pre_ping=True,  # discard stale connections
        hide_parameters=True,  # keep bound parameters out of SQL error messages
        echo=False,
    )


def create_session_factory(
    engine: AsyncEngine | None = None,
) -> async_sessionmaker[AsyncSession]:
    """Create the session factory; bind it later with `configure(bind=...)`."""
    return async_sessionmaker(
        bind=engine,
        class_=AsyncSession,
        sync_session_class=OrgBoundSession,
        expire_on_commit=False,  # avoid implicit I/O after commit
        autoflush=False,
    )


# The PostgreSQL setting the row-level security policies of organization
# tables compare `org_id` with; documentation/database.md#row-level-security.
ORG_SETTING = "app.org_id"
_ORG_INFO_KEY = "app.org_id"
_SET_ORG = text("SELECT set_config('app.org_id', :org_id, true)")


class OrgBoundSession(Session):
    """A session that re-applies its organization binding in every transaction.

    `set_config(..., true)` lasts one transaction, and a service may commit
    more than once per request; `bind_org` stores the id on the session so
    the next transaction gets it too. Transaction-local, so it also works
    through pgBouncer in transaction mode.
    """


@event.listens_for(OrgBoundSession, "after_begin")
def _apply_org_binding(
    session: Session, _transaction: SessionTransaction, connection: Connection
) -> None:
    org_id = session.info.get(_ORG_INFO_KEY)
    if org_id is not None:
        connection.execute(_SET_ORG, {"org_id": str(org_id)})


async def bind_org(db: AsyncSession, org_id: uuid.UUID) -> None:
    """Scope the session's organization tables to `org_id` (row-level security).

    Applies at once and at the start of every later transaction of the
    session. A session without a binding sees no row of an organization
    table.

    Args:
        db: The request's or task's session.
        org_id: The organization the caller acts in.
    """
    db.info[_ORG_INFO_KEY] = org_id
    await db.execute(_SET_ORG, {"org_id": str(org_id)})


def _redact_db_secrets(message: str, url: URL) -> str:
    """Remove the database URL and password from an error message.

    Driver errors can echo DSN fragments; the password must never reach logs.
    """
    masked = message.replace(
        url.render_as_string(hide_password=False),
        url.render_as_string(hide_password=True),
    )
    if url.password:
        masked = masked.replace(str(url.password), "***")
    return masked


async def init_db(engine: AsyncEngine, settings: Settings) -> None:
    """Verify the database is reachable on startup."""
    url = settings.database_url()
    try:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
        logger.info("db.pool_init", url=url.render_as_string(hide_password=True))
    except Exception as e:  # noqa: BLE001 - every failure is re-raised without the DSN
        error = _redact_db_secrets(str(e), url)
        logger.error("db.pool_init_failed", error_type=type(e).__name__, error=error)
        # `from None`: the chained original exception could print the raw DSN.
        raise RuntimeError(
            f"Database connection failed ({type(e).__name__}): {error}"
        ) from None


async def close_db(engine: AsyncEngine) -> None:
    """Dispose the engine / connection pool on shutdown."""
    await engine.dispose()
    logger.info("db.pool_closed")


async def get_db(request: Request) -> AsyncIterator[AsyncSession]:
    """Yield a session from the factory the lifespan bound to the engine."""
    session_factory: async_sessionmaker[AsyncSession] = (
        request.app.state.session_factory
    )
    async with session_factory() as session:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise


# Use this alias instead of `db: AsyncSession = Depends(get_db)`.
DbSession = Annotated[AsyncSession, Depends(get_db)]
