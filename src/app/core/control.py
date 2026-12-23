"""The control channel: tell every process that some shared state changed.

A change is announced on Redis pub/sub after its commit. The message holds
only the kind of change; each process runs a handler that reloads that state
from PostgreSQL, the source of truth. A lost message costs only time: every
handler also runs after each (re)connect and at least every
`RUNTIME_RELOAD_SECONDS`. See documentation/runtime-config.md#the-control-channel.
"""

import asyncio
import contextlib
import functools
import time
from collections.abc import Awaitable, Callable, Mapping
from typing import cast

import redis.asyncio as redis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings, runtime_environment
from app.core.errors import log_unexpected_error
from app.core.jobs.pauses import (
    PAUSES_CHANGED,
    install_pauses,
    refresh_pauses,
    reload_pauses,
)
from app.core.log_levels.state import install_log_levels, refresh_log_levels
from app.core.logging import get_logger
from app.core.registry import Registry
from app.core.runtime.state import install_runtime, refresh_runtime, reload_runtime

logger = get_logger(__name__)

CONTROL_CHANNEL = "app:control"
# The kinds of change; a process ignores a kind it has no handler for.
RUNTIME_CHANGED = "runtime"
LOG_LEVELS_CHANGED = "log_levels"

# Wait before subscribing again after Redis was unreachable.
_RETRY_SECONDS = 2.0

type ControlHandler = Callable[[], Awaitable[None]]


async def announce(client: redis.Redis, kind: str) -> None:
    """Tell every process that `kind` changed; logs instead of raising.

    Call it after the commit of the change. If Redis is down the change
    still reaches every process with its next periodic reload.
    """
    try:
        await client.publish(CONTROL_CHANNEL, kind)
    except redis.RedisError as exc:
        logger.warning(
            "control.announce_failed", kind=kind, error_type=type(exc).__name__
        )


async def run_control_loop(
    client: redis.Redis,
    handlers: Mapping[str, ControlHandler],
    *,
    refresh_seconds: float,
) -> None:
    """Run the handler of every announced kind until cancelled.

    Every handler also runs after each subscribe (announcements may have
    been missed while disconnected) and when `refresh_seconds` passed
    without running it. Handlers run one at a time, so two reloads of the
    same state never overlap.
    """
    last_refresh = float("-inf")
    while True:
        try:
            async with client.pubsub(ignore_subscribe_messages=True) as pubsub:
                await pubsub.subscribe(CONTROL_CHANNEL)
                await _run_all(handlers)
                last_refresh = time.monotonic()
                while True:
                    wait = last_refresh + refresh_seconds - time.monotonic()
                    # redis-py types the message values partly as Unknown.
                    message = cast(
                        "Mapping[str, object] | None",
                        await pubsub.get_message(timeout=max(0.0, wait)),
                    )
                    if message is not None:
                        await _run_kind(handlers, message["data"])
                    if time.monotonic() - last_refresh >= refresh_seconds:
                        await _run_all(handlers)
                        last_refresh = time.monotonic()
        except (redis.ConnectionError, redis.TimeoutError) as exc:
            logger.warning(
                "control.channel_unavailable",
                error_type=type(exc).__name__,
                retry_in_seconds=_RETRY_SECONDS,
            )
            if time.monotonic() - last_refresh >= refresh_seconds:
                await _run_all(handlers)
                last_refresh = time.monotonic()
            await asyncio.sleep(_RETRY_SECONDS)


async def _run_kind(handlers: Mapping[str, ControlHandler], data: object) -> None:
    kind = data.decode("utf-8", "replace") if isinstance(data, bytes) else str(data)
    handler = handlers.get(kind)
    if handler is None:
        logger.warning("control.unknown_kind", kind=kind[:64])
        return
    await _run(kind, handler)


async def _run_all(handlers: Mapping[str, ControlHandler]) -> None:
    for kind, handler in handlers.items():
        await _run(kind, handler)


async def _run(kind: str, handler: ControlHandler) -> None:
    try:
        await handler()
    except Exception as exc:  # noqa: BLE001 - one failed reload must not end the loop
        log_unexpected_error(logger.bind(kind=kind), "control.handler_failed", exc)


async def start_control(
    registry: Registry,
    session_factory: async_sessionmaker[AsyncSession],
    client: redis.Redis,
    settings: Settings,
) -> asyncio.Task[None]:
    """Load the process's shared state and start following its changes.

    Installs the registry for runtime flags and settings with the
    settings' defaults from the `RUNTIME_*` variables, loads their
    snapshot and the paused tasks (a failure stops the startup, like an
    unreachable database) and starts `run_control_loop` as a background
    task. The loop's first round applies the runtime log levels.

    Returns:
        The loop's task; pass it to `stop_control` at shutdown.
    """
    install_runtime(
        registry,
        notify=functools.partial(announce, client, RUNTIME_CHANGED),
        environment=runtime_environment(settings),
    )
    install_log_levels(notify=functools.partial(announce, client, LOG_LEVELS_CHANGED))
    install_pauses(notify=functools.partial(announce, client, PAUSES_CHANGED))
    await reload_runtime(session_factory)
    await reload_pauses(session_factory)
    handlers: dict[str, ControlHandler] = {
        RUNTIME_CHANGED: functools.partial(refresh_runtime, session_factory),
        LOG_LEVELS_CHANGED: functools.partial(refresh_log_levels, client),
        PAUSES_CHANGED: functools.partial(refresh_pauses, session_factory),
    }
    return asyncio.create_task(
        run_control_loop(
            client, handlers, refresh_seconds=settings.RUNTIME_RELOAD_SECONDS
        ),
        name="control-loop",
    )


async def stop_control(task: asyncio.Task[None]) -> None:
    """Cancel the control loop and wait for it to end."""
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
