"""Shared by the `flag` and `setting` commands: a session with the runtime installed."""

import asyncio
import functools
import sys
from collections.abc import AsyncGenerator, Coroutine
from contextlib import asynccontextmanager
from typing import Any

import redis.asyncio as redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.cache import close_redis, open_redis
from app.core.config import get_settings
from app.core.control import RUNTIME_CHANGED, announce
from app.core.database import build_engine, close_db, create_session_factory
from app.core.logging import setup_logging
from app.core.registry import Registry, build_registry
from app.core.runtime import RuntimeConfigError, install_runtime
from app.modules import MODULES


def run(command: Coroutine[Any, Any, int]) -> int:
    """Run one command on a SelectorEventLoop (psycopg refuses the Proactor loop).

    A change the declarations refuse prints its reason and exits with 1.
    """
    try:
        return asyncio.run(command, loop_factory=asyncio.SelectorEventLoop)
    except RuntimeConfigError as exc:
        sys.stderr.write(f"error: {exc}\n")
        return 1


@asynccontextmanager
async def runtime_session() -> AsyncGenerator[tuple[AsyncSession, Registry]]:
    """A session as the application role, with the registry of `MODULES` installed.

    Changes are announced on the control channel. Without Redis they still
    count; the processes see them with their next periodic reload.
    """
    settings = get_settings()
    setup_logging(settings, stream=sys.stderr)
    registry = build_registry(MODULES)
    engine = build_engine(settings)
    client: redis.Redis | None = None
    try:
        try:
            client = await open_redis(settings)
        except redis.RedisError:
            sys.stderr.write(
                "warning: Redis is unreachable; running processes apply the change "
                f"within {settings.RUNTIME_RELOAD_SECONDS:g} s\n"
            )
        notify = (
            functools.partial(announce, client, RUNTIME_CHANGED)
            if client is not None
            else None
        )
        install_runtime(registry, notify=notify)
        async with create_session_factory(engine)() as db:
            yield db, registry
    finally:
        if client is not None:
            await close_redis(client)
        await close_db(engine)
