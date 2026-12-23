"""The queue state the admin overview reads: stream, retries, workers, scheduler.

Everything runs against the real Redis container with the code the worker
and the scheduler use to write their presence.
"""

import asyncio
import datetime as dt
import json

import pytest
import redis.asyncio as redis
from taskiq import BrokerMessage, ScheduledTask

from app.core.config import get_settings
from app.core.jobs import (
    QueueState,
    RunningTask,
    WorkerPresence,
    open_state_redis,
    read_queue_state,
    run_presence_loop,
    stop_presence,
)
from app.core.jobs.presence import PRESENCE_TTL_SECONDS, WORKER_PRESENCE_PREFIX
from app.core.tasks import (
    SCHEDULER_PRESENCE_PREFIX,
    SCHEDULER_PRESENCE_TTL_SECONDS,
    build_broker,
    build_retry_source,
)
from tests.helpers import run_async
from tests.jobs_harness import ARGUMENT_MARKER


def _state() -> QueueState:
    async def read() -> QueueState:
        client = open_state_redis(get_settings())
        try:
            return await read_queue_state(client)
        finally:
            await client.aclose()

    return run_async(read())


def _message(n: int) -> BrokerMessage:
    return BrokerMessage(task_id=f"t-{n}", task_name="probe", message=b"{}", labels={})


def _schedule(when: dt.datetime) -> ScheduledTask:
    return ScheduledTask(task_name="probe", labels={}, args=[], kwargs={}, time=when)


class TestStream:
    def test_an_untouched_redis_has_an_empty_queue(self) -> None:
        state = _state()

        assert (state.length, state.in_flight, state.oldest_idle_seconds) == (0, 0, 0)
        assert (state.retries_waiting, state.next_retry_at) == (0, None)
        assert state.workers == ()
        assert state.schedulers == ()
        assert state.scheduler_warning is False

    def test_waiting_and_in_flight_entries_are_told_apart(self) -> None:
        async def scenario() -> None:
            broker = build_broker(get_settings())
            await broker.startup()
            try:
                await broker.kick(_message(1))
                listener = broker.listen()
                await anext(listener)  # delivered, never acknowledged
                await listener.aclose()
                await broker.kick(_message(2))  # nobody has read it yet
            finally:
                await broker.shutdown()

        run_async(scenario())
        state = _state()

        assert state.length == 2
        assert state.in_flight == 1
        assert state.oldest_idle_seconds >= 0

    def test_an_unreachable_redis_raises_instead_of_answering_zeros(self) -> None:
        async def read() -> None:
            client = redis.Redis.from_url(
                "redis://127.0.0.1:1/1", decode_responses=True, socket_timeout=1
            )
            try:
                await read_queue_state(client)
            finally:
                await client.aclose()

        with pytest.raises(redis.RedisError):
            run_async(read())


class TestRetries:
    def test_waiting_retries_are_counted_with_the_earliest_minute(self) -> None:
        soon = dt.datetime.now(dt.UTC).replace(second=0, microsecond=0) + dt.timedelta(
            hours=1
        )

        async def scenario() -> None:
            source = build_retry_source(get_settings())
            try:
                await source.add_schedule(_schedule(soon + dt.timedelta(hours=1)))
                await source.add_schedule(_schedule(soon))
                await source.add_schedule(_schedule(soon))
            finally:
                await source.shutdown()

        run_async(scenario())
        state = _state()

        assert state.retries_waiting == 3
        assert state.next_retry_at == soon


class TestWorkers:
    def test_a_running_presence_loop_is_listed_until_it_stops(self) -> None:
        async def scenario() -> tuple[QueueState, int, QueueState]:
            client = open_state_redis(get_settings())
            presence = WorkerPresence("9.9.9")
            presence.start(client)
            presence.running["t-1"] = RunningTask(
                task_name="jobsprobe.record", started_at=dt.datetime.now(dt.UTC)
            )
            presence.processed = 7
            presence.failed = 2
            loop = asyncio.create_task(run_presence_loop(presence))
            try:
                async with asyncio.timeout(10):
                    while not await client.exists(presence.key):  # noqa: ASYNC110 - the loop signals nothing
                        await asyncio.sleep(0.02)
                live = await read_queue_state(client)
                ttl = int(await client.ttl(presence.key))
            finally:
                await stop_presence(presence, loop)
            gone = await read_queue_state(client)
            await client.aclose()
            return live, ttl, gone

        live, ttl, gone = run_async(scenario())

        [worker] = live.workers
        assert worker.version == "9.9.9"
        assert (worker.processed, worker.failed) == (7, 2)
        assert [run.task_name for run in worker.running] == ["jobsprobe.record"]
        assert 0 < ttl <= PRESENCE_TTL_SECONDS
        assert gone.workers == ()

    def test_a_killed_worker_leaves_a_key_that_expires(self) -> None:
        """No delete at exit: only the expiry removes it, so it must have one."""

        async def scenario() -> int:
            client = open_state_redis(get_settings())
            presence = WorkerPresence("1.0")
            presence.start(client)
            loop = asyncio.create_task(run_presence_loop(presence))
            try:
                async with asyncio.timeout(10):
                    while not await client.exists(presence.key):  # noqa: ASYNC110 - the loop signals nothing
                        await asyncio.sleep(0.02)
                return int(await client.ttl(presence.key))
            finally:
                loop.cancel()
                await asyncio.gather(loop, return_exceptions=True)
                await client.delete(presence.key)
                await client.aclose()

        assert 0 < run_async(scenario()) <= PRESENCE_TTL_SECONDS

    def test_the_presence_payload_names_no_arguments(self) -> None:
        presence = WorkerPresence("1.0")
        presence.running["t-1"] = RunningTask(
            task_name="jobsprobe.fail", started_at=dt.datetime.now(dt.UTC)
        )

        assert ARGUMENT_MARKER not in json.dumps(presence.payload())
        assert set(presence.payload()) == {
            "id",
            "host",
            "pid",
            "version",
            "started_at",
            "running",
            "processed",
            "failed",
        }

    def test_an_unreadable_presence_value_is_skipped(self) -> None:
        async def scenario() -> QueueState:
            client = open_state_redis(get_settings())
            try:
                await client.set(f"{WORKER_PRESENCE_PREFIX}:broken", "not json")
                return await read_queue_state(client)
            finally:
                await client.aclose()

        assert run_async(scenario()).workers == ()


class TestScheduler:
    @staticmethod
    def _tick(*instance_ids: str) -> None:
        async def scenario() -> None:
            for instance_id in instance_ids:
                source = build_retry_source(get_settings())
                source._instance_id = instance_id  # noqa: SLF001 - two processes in one test
                try:
                    await source.get_schedules()
                finally:
                    await source.shutdown()

        run_async(scenario())

    def test_one_scheduler_is_no_warning(self) -> None:
        self._tick("host-a:1")

        state = _state()

        assert [instance.id for instance in state.schedulers] == ["host-a:1"]
        assert state.scheduler_warning is False

    def test_two_schedulers_are_a_warning(self) -> None:
        self._tick("host-a:1", "host-b:2")

        state = _state()

        assert [instance.id for instance in state.schedulers] == [
            "host-a:1",
            "host-b:2",
        ]
        assert state.scheduler_warning is True

    def test_the_scheduler_key_expires(self) -> None:
        self._tick("host-a:1")

        async def ttl() -> int:
            client = open_state_redis(get_settings())
            try:
                return int(await client.ttl(f"{SCHEDULER_PRESENCE_PREFIX}:host-a:1"))
            finally:
                await client.aclose()

        assert 0 < run_async(ttl()) <= SCHEDULER_PRESENCE_TTL_SECONDS
