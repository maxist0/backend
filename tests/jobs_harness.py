"""A real worker for the jobs tests, next to an app on the real Redis stream.

The worker is what `python -m app.worker` runs minus the process: a
`ReconnectingStreamBroker` on the test Redis, taskiq's receiver, the job
tracking and the retry middleware in the worker's order, and the task
database. It runs on the event loop of an entered `TestClient`
(`call_in_app`), so a test drives the API with the client and sees the
worker act on the messages the API's relay sent into the stream.

Probe tasks and the probe module `jobsprobe` live here too, because the
admin job start and the pause tests need tasks the built-in modules do not
declare. Importing this file registers the tasks on taskiq's shared broker.
"""

import asyncio
import contextlib
import sys
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from typing import Any

import pytest
import redis.asyncio as redis_async
from fastapi import APIRouter
from fastapi.testclient import TestClient
from pydantic import BaseModel, Field
from taskiq import AcknowledgeType, AsyncBroker
from taskiq.api import run_receiver_task
from taskiq.decor import AsyncTaskiqDecoratedTask

from app.core import (
    AdminContribution,
    AdminJob,
    Module,
    Permission,
    TransientTaskError,
    task,
)
from app.core.config import get_settings
from app.core.jobs import (
    JobTrackingMiddleware,
    WorkerPresence,
    open_state_redis,
    run_presence_loop,
    stop_presence,
)
from app.core.registry import Registry
from app.core.tasks import (
    DEADLINE_LABEL,
    TASK_CONSUMER_GROUP,
    TASK_STREAM,
    OverdueListScheduleSource,
    build_broker,
    build_retry_middleware,
    build_retry_source,
    close_task_db,
    open_task_db,
    with_deadline,
)
from app.modules import MODULES
from tests.helpers import app_of, call_in_app

# Never allowed to reach a run record, a log line or a presence key: the first
# is a task argument, the second the text of the error a task raises.
ARGUMENT_MARKER = "arg-marker-7f3a"
MESSAGE_MARKER = "message-marker-91bc"

RUN_PERMISSION = "jobsprobe:report.run"
OTHER_PERMISSION = "jobsprobe:report.other"

# What the probe tasks did, in order; a test reads it to see whether a task
# body ran. Cleared around every test by `probe_state`.
RAN: list[str] = []


@task(task_name="jobsprobe.record", retry_on_error=True)
async def record_task(label: str = "run") -> None:
    """Record that the body ran."""
    RAN.append(label)


@task(task_name="jobsprobe.fail")
async def fail_task(secret: str = "") -> None:
    """Fail with a non-transient error whose text names the argument."""
    RAN.append("fail")
    raise RuntimeError(f"failed for {secret} {MESSAGE_MARKER}")


@task(task_name="jobsprobe.transient", retry_on_error=True)
async def transient_task() -> None:
    """Fail with an error that may pass."""
    RAN.append("transient")
    raise TransientTaskError("later")


@task(task_name="jobsprobe.hang", retry_on_error=True, timeout=0.3)
async def hang_task() -> None:
    """Run past the `timeout` label."""
    RAN.append("hang")
    await asyncio.Event().wait()


@task(task_name="jobsprobe.counts")
async def counts_task(
    dry_run: bool = False,  # noqa: FBT001, FBT002 - a task argument arrives by keyword
) -> dict[str, int]:
    """Return counts like the cleanup tasks."""
    RAN.append("counts")
    return {"checked": 3, "dry_run": int(dry_run)}


@task(task_name="jobsprobe.tick", schedule=[{"cron": "0 0 1 1 *"}])
async def tick_task() -> None:
    """A cron task: the tests pause it and run it now."""
    RAN.append("tick")


class RebuildParams(BaseModel):
    """The parameters of the probe's admin job."""

    since: str = Field(max_length=10, description="ISO date")
    limit: int = Field(default=100, ge=1, le=1000)


class NoParams(BaseModel):
    """An admin job without parameters."""


@task(task_name="jobsprobe.rebuild")
async def rebuild_task(since: str, limit: int = 100) -> None:
    """The admin job the run permission allows."""
    RAN.append(f"rebuild:{since}:{limit}")


@task(task_name="jobsprobe.other")
async def other_task() -> None:
    """An admin job whose permission `admin` does not hold."""
    RAN.append("other")


PROBE_MODULE = Module(
    name="jobsprobe",
    router=APIRouter(),
    tasks=sys.modules[__name__],
    permissions=(
        Permission(
            name=RUN_PERMISSION,
            scope="platform",
            description="Start the probe's report job",
            default_roles=("admin",),
        ),
        Permission(
            name=OTHER_PERMISSION,
            scope="platform",
            description="Start the probe's other job",
            default_roles=("support",),
        ),
    ),
    admin=AdminContribution(
        jobs=(
            AdminJob(
                task=rebuild_task,
                params=RebuildParams,
                permission=RUN_PERMISSION,
                label_key="admin.jobsprobe.rebuild",
            ),
            AdminJob(
                task=other_task,
                params=NoParams,
                permission=OTHER_PERMISSION,
                label_key="admin.jobsprobe.other",
            ),
        )
    ),
)


@dataclass(slots=True)
class Worker:
    """A running worker; every method runs on the app's event loop."""

    broker: AsyncBroker
    presence: WorkerPresence
    retry_source: OverdueListScheduleSource
    redis: redis_async.Redis
    receiver: asyncio.Task[None]
    presence_loop: asyncio.Task[None]

    async def send(
        self,
        target: AsyncTaskiqDecoratedTask[..., Any],
        *,
        task_id: str | None = None,
        labels: Mapping[str, object] | None = None,
        **kwargs: object,
    ) -> str:
        """Send a message like the relay: a fresh deadline unless `labels` has one.

        Returns:
            The message's task id.
        """
        kicker = target.kicker().with_broker(self.broker)
        # A copy: a shared task's kicker holds the task's own labels dict.
        merged: dict[str, Any] = {**kicker.labels, **(labels or {})}
        if DEADLINE_LABEL not in merged:
            merged = with_deadline(merged, time.time())
        kicker.labels = merged
        if task_id is not None:
            kicker = kicker.with_task_id(task_id)
        sent = await kicker.kiq(**kwargs)
        return str(sent.task_id)

    async def stream_state(self) -> tuple[int, int]:
        """Stream length and the count of delivered, not yet acknowledged entries."""
        length = int(await self.redis.xlen(TASK_STREAM))
        pending = await self.redis.xpending(TASK_STREAM, TASK_CONSUMER_GROUP)
        return length, int(pending["pending"])

    async def settle(
        self,
        timeout: float = 20.0,  # noqa: ASYNC109 - bounds a poll loop, not a call
    ) -> None:
        """Return when every message sent was acknowledged, which deletes its entry.

        Raises:
            TimeoutError: A message is still in the stream after `timeout`.
        """
        async with asyncio.timeout(timeout):
            while await self.stream_state() != (0, 0):  # noqa: ASYNC110 - polls Redis; the receiver signals nothing
                await asyncio.sleep(0.05)

    async def wait_present(
        self,
        timeout: float = 10.0,  # noqa: ASYNC109 - bounds a poll loop, not a call
    ) -> None:
        """Return when the worker's presence key is in Redis."""
        async with asyncio.timeout(timeout):
            while not await self.redis.exists(self.presence.key):  # noqa: ASYNC110 - the loop signals nothing
                await asyncio.sleep(0.02)

    async def stop(self) -> None:
        """Stop the receiver and close the worker's connections."""
        await stop_presence(self.presence, self.presence_loop)
        self.receiver.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self.receiver
        await close_task_db(self.broker.state)
        await self.redis.aclose()
        await self.retry_source.shutdown()
        await self.broker.shutdown()


async def start_worker(registry: Registry) -> Worker:
    """Start a worker for `registry`'s modules on the running loop."""
    settings = get_settings()
    retry_source = build_retry_source(settings)
    presence = WorkerPresence("test")
    broker = build_broker(settings)
    broker.add_middlewares(
        JobTrackingMiddleware(registry, presence),
        build_retry_middleware(settings, retry_source),
    )
    await broker.startup()
    await open_task_db(broker.state)
    client = open_state_redis(settings)
    presence.start(client)
    receiver = asyncio.create_task(
        run_receiver_task(broker, ack_time=AcknowledgeType.WHEN_SAVED),
        name="test-worker",
    )
    presence_loop = asyncio.create_task(
        run_presence_loop(presence), name="test-worker-presence"
    )
    return Worker(broker, presence, retry_source, client, receiver, presence_loop)


@pytest.fixture
def probe_modules(monkeypatch: pytest.MonkeyPatch) -> None:
    """Build the next app with the probe module `jobsprobe` registered last.

    List it with `usefixtures` so it runs before the app is built.
    """
    monkeypatch.setattr("app.main.MODULES", (*MODULES, PROBE_MODULE))


@pytest.fixture
def probe_state() -> Iterator[None]:
    """Forget what the probe tasks did, before and after the test."""
    RAN.clear()
    yield
    RAN.clear()


@pytest.fixture
def stack(
    probe_modules: None,  # noqa: ARG001 - must be set up before the app is built
    probe_state: None,  # noqa: ARG001 - clears the probe tasks' record around the test
    redis_broker_client: TestClient,
) -> TestClient:
    """An app whose relay sends into the real stream (`redis_broker_client`).

    With the probe module registered; see `worker` for the consumer.
    """
    return redis_broker_client


@pytest.fixture
def worker(stack: TestClient) -> Iterator[Worker]:
    """A worker consuming the stream of `stack`, stopped after the test."""
    registry: Registry = app_of(stack).state.registry
    running = call_in_app(stack, lambda: start_worker(registry))
    try:
        yield running
    finally:
        call_in_app(stack, running.stop)


def wait_until(
    client: TestClient, check: Callable[[], bool], timeout: float = 10.0
) -> None:
    """Return when `check()` holds, polling on the app's loop.

    Raises:
        TimeoutError: It still does not hold after `timeout` seconds.
    """

    async def poll() -> None:
        async with asyncio.timeout(timeout):
            while not check():  # noqa: ASYNC110 - polls process state; nothing signals it
                await asyncio.sleep(0.02)

    call_in_app(client, poll)
