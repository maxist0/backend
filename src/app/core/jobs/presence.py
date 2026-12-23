"""Who is working: worker and scheduler presence, and the queue's state.

Everything here lives in the broker's Redis (`TASKIQ_BROKER_URL`), the
"state Redis" of ADR 0035: each worker process writes a presence key every
`PRESENCE_INTERVAL_SECONDS`, the scheduler one per schedule update
(`app.core.tasks.OverdueListScheduleSource`), and `read_queue_state` reads
them together with the stream and the retry schedules.
"""

import asyncio
import contextlib
import datetime as dt
import json
import os
import socket
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Annotated, cast

import redis.asyncio as redis
from fastapi import Depends, Request

from app.core.config import Settings
from app.core.logging import get_logger
from app.core.tasks import (
    REDIS_SOCKET_TIMEOUT_SECONDS,
    RETRY_SCHEDULE_PREFIX,
    SCHEDULER_PRESENCE_PREFIX,
    TASK_CONSUMER_GROUP,
    TASK_STREAM,
)

logger = get_logger(__name__)

WORKER_PRESENCE_PREFIX = "jobs:workers"
PRESENCE_INTERVAL_SECONDS = 10.0
# Three missed writes: a worker that stopped without deleting its key
# (killed) disappears within half a minute.
PRESENCE_TTL_SECONDS = 30


def open_state_redis(settings: Settings) -> redis.Redis:
    """A client of the broker's Redis that decodes replies; opens no connection.

    Commands are bounded by the broker's socket timeout, so a down Redis
    fails a request instead of hanging it.
    """
    return redis.Redis.from_url(
        settings.TASKIQ_BROKER_URL,
        decode_responses=True,
        socket_timeout=REDIS_SOCKET_TIMEOUT_SECONDS,
        socket_connect_timeout=REDIS_SOCKET_TIMEOUT_SECONDS,
    )


def get_state_redis(request: Request) -> redis.Redis:
    """The state Redis client the API lifespan stored on `app.state`."""
    client: redis.Redis = request.app.state.state_redis
    return client


StateRedis = Annotated[redis.Redis, Depends(get_state_redis)]
"""The broker's Redis (stream, retry schedules, presence), for a route dependency."""


@dataclass(frozen=True, slots=True)
class RunningTask:
    """A task a worker process is running."""

    task_name: str
    started_at: dt.datetime


@dataclass(slots=True)
class WorkerPresence:
    """One worker process's presence: what it runs and how much it did.

    Created when the worker module is imported; `start` fills in the
    process's identity at `WORKER_STARTUP`, because the process that imports
    the module is not always the one that runs the tasks.
    """

    version: str
    worker_id: str = ""
    client: redis.Redis | None = None
    started_at: dt.datetime | None = None
    running: dict[str, RunningTask] = field(default_factory=dict[str, RunningTask])
    processed: int = 0
    failed: int = 0

    def start(self, client: redis.Redis) -> None:
        """Take the process's identity and the client to write with."""
        self.worker_id = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:6]}"
        self.client = client
        self.started_at = dt.datetime.now(dt.UTC)

    def payload(self) -> dict[str, object]:
        """The presence value; never task arguments."""
        return {
            "id": self.worker_id,
            "host": socket.gethostname(),
            "pid": os.getpid(),
            "version": self.version,
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "running": [
                {"task_name": run.task_name, "started_at": run.started_at.isoformat()}
                for run in self.running.values()
            ],
            "processed": self.processed,
            "failed": self.failed,
        }

    @property
    def key(self) -> str:
        """The presence key of this process."""
        return f"{WORKER_PRESENCE_PREFIX}:{self.worker_id}"


async def run_presence_loop(presence: WorkerPresence) -> None:
    """Write the presence key every `PRESENCE_INTERVAL_SECONDS` until cancelled."""
    while True:
        if presence.client is not None:
            try:
                await presence.client.set(
                    presence.key,
                    json.dumps(presence.payload()),
                    ex=PRESENCE_TTL_SECONDS,
                )
            except redis.RedisError as exc:
                logger.warning("jobs.presence_failed", error_type=type(exc).__name__)
        await asyncio.sleep(PRESENCE_INTERVAL_SECONDS)


async def stop_presence(presence: WorkerPresence, loop: asyncio.Task[None]) -> None:
    """Stop the loop and delete the presence key; a Redis error is only logged."""
    loop.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await loop
    if presence.client is None:
        return
    try:
        await presence.client.delete(presence.key)
    except redis.RedisError as exc:
        logger.warning("jobs.presence_failed", error_type=type(exc).__name__)


@dataclass(frozen=True, slots=True)
class WorkerState:
    """A live worker process as its presence key reports it."""

    id: str
    host: str
    pid: int
    version: str
    started_at: dt.datetime | None
    running: tuple[RunningTask, ...]
    processed: int
    failed: int


@dataclass(frozen=True, slots=True)
class SchedulerInstance:
    """A live scheduler process and its last schedule update."""

    id: str
    last_tick_at: dt.datetime


@dataclass(frozen=True, slots=True)
class QueueState:
    """The task stream, the waiting retries, the workers and the scheduler.

    Attributes:
        length: Entries in the stream (waiting and in flight).
        in_flight: Delivered and not yet acknowledged.
        oldest_idle_seconds: How long the oldest in-flight entry has waited
            for its acknowledgement; 0 when none is in flight.
        retries_waiting: Retry schedules not yet sent.
        next_retry_at: The minute the next retry is due; None when none waits.
        workers: Live worker processes.
        schedulers: Live scheduler processes.
    """

    length: int
    in_flight: int
    oldest_idle_seconds: float
    retries_waiting: int
    next_retry_at: dt.datetime | None
    workers: tuple[WorkerState, ...]
    schedulers: tuple[SchedulerInstance, ...]

    @property
    def scheduler_warning(self) -> bool:
        """More than one scheduler runs; ADR 0009 requires exactly one."""
        return len(self.schedulers) > 1


async def read_queue_state(client: redis.Redis) -> QueueState:
    """Read the queue's state from the state Redis.

    Args:
        client: A client that decodes replies (`StateRedis`).

    Raises:
        redis.RedisError: Redis is unreachable.
    """
    length = int(await client.xlen(TASK_STREAM))
    in_flight, oldest_idle = await _pending(client)
    retries, next_retry = await _retries(client)
    workers = tuple(
        _worker_state(value)
        for value in await _values(client, f"{WORKER_PRESENCE_PREFIX}:*")
    )
    schedulers = tuple(
        SchedulerInstance(
            id=str(value["id"]),
            last_tick_at=dt.datetime.fromisoformat(str(value["last_tick_at"])),
        )
        for value in await _values(client, f"{SCHEDULER_PRESENCE_PREFIX}:*")
    )
    return QueueState(
        length=length,
        in_flight=in_flight,
        oldest_idle_seconds=oldest_idle,
        retries_waiting=retries,
        next_retry_at=next_retry,
        workers=tuple(sorted(workers, key=lambda worker: worker.id)),
        schedulers=tuple(sorted(schedulers, key=lambda instance: instance.id)),
    )


async def _pending(client: redis.Redis) -> tuple[int, float]:
    try:
        summary = cast(
            "Mapping[str, object]",
            await client.xpending(TASK_STREAM, TASK_CONSUMER_GROUP),
        )
    except redis.ResponseError as exc:
        # No stream or no group yet: nothing was ever delivered.
        if "NOGROUP" in str(exc):
            return 0, 0.0
        raise
    count = int(cast("int", summary.get("pending") or 0))
    if not count:
        return 0, 0.0
    oldest = cast(
        "list[Mapping[str, object]]",
        await client.xpending_range(
            TASK_STREAM, TASK_CONSUMER_GROUP, min="-", max="+", count=1
        ),
    )
    idle_ms = int(cast("int", oldest[0]["time_since_delivered"])) if oldest else 0
    return count, idle_ms / 1000


async def _retries(client: redis.Redis) -> tuple[int, dt.datetime | None]:
    count = 0
    earliest: dt.datetime | None = None
    async for key in client.scan_iter(f"{RETRY_SCHEDULE_PREFIX}:time:*"):
        waiting = int(await client.llen(key))
        if not waiting:
            continue
        count += waiting
        try:
            due = dt.datetime.strptime(
                str(key).split(":", 2)[2], "%Y-%m-%dT%H:%M"
            ).replace(tzinfo=dt.UTC)
        except ValueError:
            continue
        earliest = due if earliest is None else min(earliest, due)
    return count, earliest


async def _values(client: redis.Redis, pattern: str) -> list[dict[str, object]]:
    keys = [key async for key in client.scan_iter(pattern)]
    if not keys:
        return []
    values: list[dict[str, object]] = []
    for raw in await client.mget(keys):
        if raw is None:
            continue
        try:
            values.append(json.loads(raw))
        except ValueError:
            logger.warning("jobs.presence_unreadable", pattern=pattern)
    return values


def _worker_state(value: Mapping[str, object]) -> WorkerState:
    started = value.get("started_at")
    running = cast("list[Mapping[str, object]]", value.get("running") or [])
    return WorkerState(
        id=str(value.get("id", "")),
        host=str(value.get("host", "")),
        pid=int(cast("int", value.get("pid") or 0)),
        version=str(value.get("version", "")),
        started_at=dt.datetime.fromisoformat(str(started)) if started else None,
        running=tuple(
            RunningTask(
                task_name=str(run["task_name"]),
                started_at=dt.datetime.fromisoformat(str(run["started_at"])),
            )
            for run in running
        ),
        processed=int(cast("int", value.get("processed") or 0)),
        failed=int(cast("int", value.get("failed") or 0)),
    )
