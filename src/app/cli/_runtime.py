"""CLI sessions as the application role, with the registry of `MODULES` installed."""

import argparse
import asyncio
import functools
import sys
from collections.abc import AsyncGenerator, Awaitable, Callable, Coroutine
from contextlib import asynccontextmanager
from typing import Any

import redis.asyncio as redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import AuditReason, ReasonCategory
from app.core.cache import close_redis, open_redis
from app.core.config import get_settings, runtime_environment
from app.core.control import LOG_LEVELS_CHANGED, RUNTIME_CHANGED, announce
from app.core.database import build_engine, close_db, create_session_factory
from app.core.log_levels import LogLevelError, install_log_levels
from app.core.logging import setup_logging
from app.core.registry import Registry, build_registry
from app.core.runtime import RuntimeConfigError, install_runtime
from app.modules import MODULES


def add_reason_arguments(command: argparse.ArgumentParser) -> None:
    """Add `--reason-category` and `--reason` to a command that changes state.

    Both go into the change's audit event (documentation/audit.md#reasons).
    `main` refuses `--reason` without `--reason-category`.
    """
    command.add_argument(
        "--reason-category",
        type=ReasonCategory,
        choices=list(ReasonCategory),
        metavar="CATEGORY",
        help="why, kept in the audit event: "
        + ", ".join(category.value for category in ReasonCategory),
    )
    command.add_argument(
        "--reason",
        metavar="TEXT",
        help="why, as free text (needs --reason-category); deleted with the "
        "audit client data after AUDIT_PII_RETENTION_DAYS",
    )


def reason_of(args: argparse.Namespace) -> AuditReason | None:
    """The `AuditReason` of a command's `--reason-category` and `--reason`."""
    category: ReasonCategory | None = getattr(args, "reason_category", None)
    if category is None:
        return None
    return AuditReason(category, getattr(args, "reason", None))


def run(command: Coroutine[Any, Any, int]) -> int:
    """Run one command on a SelectorEventLoop (psycopg refuses the Proactor loop).

    A change the rules refuse prints its reason and exits with 1, as does
    a command that needs Redis while it is unreachable.
    """
    try:
        return asyncio.run(command, loop_factory=asyncio.SelectorEventLoop)
    except (RuntimeConfigError, LogLevelError) as exc:
        sys.stderr.write(f"error: {exc}\n")
        return 1
    except (redis.ConnectionError, redis.TimeoutError) as exc:
        sys.stderr.write(f"error: Redis is unreachable ({type(exc).__name__})\n")
        return 1
    except redis.RedisError as exc:
        # The server answered but refused the command (an old version, a
        # wrong type); its text holds command and key names, no secrets.
        sys.stderr.write(f"error: Redis refused a command: {exc}\n")
        return 1


@asynccontextmanager
async def runtime_session() -> AsyncGenerator[tuple[AsyncSession, Registry]]:
    """A session as the application role, with the registry of `MODULES` installed.

    Changes are announced on the control channel. Without Redis they still
    count; the processes see them with their next periodic reload.
    """
    settings = get_settings()
    async with _session(require_redis=False) as (db, registry, client):
        if client is None:
            sys.stderr.write(
                "warning: Redis is unreachable; running processes apply the change "
                f"within {settings.RUNTIME_RELOAD_SECONDS:g} s\n"
            )
        yield db, registry


@asynccontextmanager
async def app_session() -> AsyncGenerator[AsyncSession]:
    """A session as the application role, for state that lives only in PostgreSQL.

    Platform roles are resolved from the database on every check, so no
    process needs an announcement and an unreachable Redis is not reported.
    """
    async with _session(require_redis=False) as (db, _registry, _client):
        yield db


@asynccontextmanager
async def control_session() -> AsyncGenerator[tuple[AsyncSession, redis.Redis]]:
    """Like `runtime_session`, for state that lives in Redis (log levels).

    Raises:
        redis.RedisError: Redis is unreachable.
    """
    async with _session(require_redis=True) as (db, _registry, client):
        if client is None:  # pragma: no cover - require_redis raised instead
            raise redis.ConnectionError("no Redis client")
        yield db, client


@asynccontextmanager
async def _session(
    *, require_redis: bool
) -> AsyncGenerator[tuple[AsyncSession, Registry, redis.Redis | None]]:
    settings = get_settings()
    setup_logging(settings, stream=sys.stderr)
    registry = build_registry(MODULES)
    engine = build_engine(settings)
    client: redis.Redis | None = None
    try:
        try:
            client = await open_redis(settings)
        except redis.RedisError:
            if require_redis:
                raise
        install_runtime(
            registry,
            notify=_announcer(client, RUNTIME_CHANGED),
            environment=runtime_environment(settings),
        )
        install_log_levels(notify=_announcer(client, LOG_LEVELS_CHANGED))
        async with create_session_factory(engine)() as db:
            yield db, registry, client
    finally:
        if client is not None:
            await close_redis(client)
        await close_db(engine)


def _announcer(
    client: redis.Redis | None, kind: str
) -> Callable[[], Awaitable[None]] | None:
    return None if client is None else functools.partial(announce, client, kind)
