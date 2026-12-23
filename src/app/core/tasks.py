"""Taskiq: the shared task decorator, broker and scheduler builders.

Delivery, retries and task sessions: documentation/redis.md#background-jobs.
Declaring a task reads no settings. The composition roots (`app.worker`, the
API lifespan) build the broker and import the module tasks; this file never does.
"""

import asyncio
import datetime as dt
import functools
import json
import os
import socket
import time
import uuid
from collections.abc import (
    AsyncGenerator,
    Awaitable,
    Callable,
    Coroutine,
    Mapping,
)
from contextlib import asynccontextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any, override

import psycopg
import redis.exceptions
from prometheus_client import Counter
from redis.asyncio import Redis
from sqlalchemy.exc import DBAPIError
from sqlalchemy.exc import OperationalError as SAOperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from taskiq import (
    AckableMessage,
    AsyncBroker,
    ScheduledTask,
    ScheduleSource,
    TaskiqDepends,
    TaskiqEvents,
    TaskiqMiddleware,
    TaskiqScheduler,
    TaskiqState,
    async_shared_broker,
)
from taskiq.decor import AsyncTaskiqDecoratedTask
from taskiq.middlewares import PrometheusMiddleware, SmartRetryMiddleware
from taskiq.schedule_sources import LabelScheduleSource
from taskiq.serializers import JSONSerializer
from taskiq_redis import (
    ListRedisScheduleSource,
    RedisAsyncResultBackend,
    RedisStreamBroker,
)

from app.core.config import Settings, get_settings
from app.core.database import (
    build_engine,
    close_db,
    create_session_factory,
    ensure_supported_event_loop,
    init_db,
)
from app.core.errors import sqlstate
from app.core.logging import get_logger, setup_logging

logger = get_logger(__name__)

# Not the former list key `taskiq`: XADD on an existing list key fails with
# WRONGTYPE, and a Redis that still holds old list messages would refuse
# every enqueue.
TASK_STREAM = "taskiq:tasks"

# Approximate trimming (`MAXLEN ~`) keeps the stream bounded; acknowledged
# entries stay in a stream until trimmed. Trimming drops the oldest entries
# whether they were processed or not, so the bound is far above any backlog
# this app expects (a task message is well under 1 KiB, about 50 MiB at most).
TASK_STREAM_MAXLEN = 100_000

# A delivered message that is not acknowledged within this time is handed to
# another worker (XAUTOCLAIM). It must exceed the longest task run: a mail
# send is at most about seven SMTP steps, each bounded by fastapi-mail's
# 60 s timeout (connect, EHLO, STARTTLS, AUTH, MAIL, RCPT, DATA).
REDELIVERY_IDLE_MS = 600_000

# XREADGROUP blocks this long when the stream is empty. It must stay below
# the socket read timeout, or an idle worker gets redis TimeoutError.
XREAD_BLOCK_MS = 2_000
REDIS_SOCKET_TIMEOUT_SECONDS = 5.0

# Pause before the worker reads again after Redis was unreachable.
BROKER_RECONNECT_SECONDS = 5.0

# Nothing in the app reads task results; they only help when inspecting a
# task, so they expire after an hour instead of staying in Redis forever.
TASK_RESULT_TTL_SECONDS = 3_600

# A colon in the prefix breaks ListRedisScheduleSource: it parses the time
# out of `<prefix>:time:<time>` with `key.split(":", 2)[2]`, so overdue
# retries would never be found again.
RETRY_SCHEDULE_PREFIX = "taskiq_retry"

# taskiq-redis' default group name, named here because the queue state
# (`app.core.jobs.read_queue_state`) reads the group's pending entries.
TASK_CONSUMER_GROUP = "taskiq"

# Labels of a task message. `timeout` is taskiq's own (receiver.py wraps the
# run in `anyio.fail_after`); the others are read by `app.core.jobs`.
TIMEOUT_LABEL = "timeout"
MAX_AGE_LABEL = "max_age_seconds"
# Unix time after which a run is dead-lettered as `expired`; set by the relay.
DEADLINE_LABEL = "job_deadline"
# A "run now" from the admin: the run passes a pause of its task.
FORCE_LABEL = "job_force"
# The request that published the message; bound into the task's log context.
REQUEST_ID_LABEL = "request_id"
# The `job_dispatches` row an admin's replay or start sent; set by the relay
# and stored in `job_runs.dispatch_id`. A retry keeps it with the other labels.
DISPATCH_ID_LABEL = "job_dispatch_id"

# Every task gets these unless it sets its own. The timeout must stay below
# REDELIVERY_IDLE_MS, or a slow run is handed to a second worker while the
# first still runs; `build_registry` refuses a module task that breaks it.
DEFAULT_TASK_TIMEOUT_SECONDS = 300
# How long after the relay sent it a message may still run; a mail older
# than a day is no use (its link has expired).
DEFAULT_TASK_MAX_AGE_SECONDS = 86_400

# A retry schedule is kept this long past its message's deadline, so a late
# run still reaches the worker and is dead-lettered as `expired` instead of
# vanishing; after that the keys expire (Redis memory stays bounded).
RETRY_SCHEDULE_GRACE_SECONDS = 86_400

# The scheduler writes `<prefix>:<instance>` on every schedule update (once
# a minute); `app.core.jobs.read_queue_state` reports two live ones.
SCHEDULER_PRESENCE_PREFIX = "jobs:scheduler"
SCHEDULER_PRESENCE_TTL_SECONDS = 180


class TransientTaskError(Exception):
    """A task failed for a reason that may pass (network, a busy server).

    Retried for tasks labelled `retry_on_error=True`. taskiq logs the message,
    so it must hold no personal data; see documentation/redis.md#background-jobs.
    """


class TaskDatabaseError(RuntimeError):
    """A task failed on a database error; carries only its types and SQLSTATE.

    Raised by `task` instead of the driver's error, whose message taskiq would
    log and store although it can quote row values.
    """


class TransientTaskDatabaseError(TaskDatabaseError, TransientTaskError):
    """A database error that may pass (lost connection, deadlock); retried."""


# What the retry middleware retries: `TimeoutError` is what taskiq raises
# for a run past its `timeout` label (`anyio.fail_after`, receiver.py).
TRANSIENT_ERRORS: tuple[type[BaseException], ...] = (TransientTaskError, TimeoutError)


# PostgreSQL error codes (Appendix A of the PostgreSQL documentation):
# 40001 serialization_failure and 40P01 deadlock_detected ask the client to
# retry the transaction; 57P01 admin_shutdown ends the connection on a
# server restart; class 08 is connection_exception.
_TRANSIENT_SQLSTATES = frozenset({"40001", "40P01", "57P01"})
_TRANSIENT_SQLSTATE_CLASS = "08"


def task_database_error(exc: DBAPIError | psycopg.Error) -> TaskDatabaseError:
    """Replace a database error by one without the server's message.

    Args:
        exc: The SQLAlchemy-wrapped or raw psycopg error.

    Returns:
        `TransientTaskDatabaseError` for a lost or refused connection, a
        deadlock, a serialization failure or an admin shutdown, otherwise
        `TaskDatabaseError`. The message is `<type> (<driver type>,
        SQLSTATE <code>)`.
    """
    if isinstance(exc, DBAPIError):
        code = sqlstate(exc)
        driver = type(exc.orig).__name__
        # An error raised before the server answered (refused connection,
        # timeout) has no SQLSTATE; SQLAlchemy reports it as OperationalError.
        no_answer = code is None and isinstance(exc, SAOperationalError)
        transient = no_answer or exc.connection_invalidated
    else:
        code = exc.sqlstate
        driver = type(exc).__name__
        transient = code is None and isinstance(exc, psycopg.OperationalError)
    if code is not None:
        transient = (
            transient
            or code in _TRANSIENT_SQLSTATES
            or code.startswith(_TRANSIENT_SQLSTATE_CLASS)
        )
    message = f"{type(exc).__name__} ({driver}, SQLSTATE {code or 'none'})"
    if transient:
        return TransientTaskDatabaseError(message)
    return TaskDatabaseError(message)


TASKS_SKIPPED = Counter(
    "tasks_skipped_module_disabled_total",
    "Task runs skipped because the kill switch of their module was off.",
    ["task_name"],
)


@dataclass(slots=True)
class _Gate:
    # Asked with the task name before each run; None runs every task. Set by
    # `install_runtime` (the kill switches), which this file cannot import:
    # the runtime package imports the audit package, whose tasks import this.
    allows: Callable[[str], bool] | None = None


_gate = _Gate()


def set_task_gate(allows: Callable[[str], bool] | None) -> None:
    """Decide before each task run whether it runs; `None` runs every task."""
    _gate.allows = allows


class SkipReason(StrEnum):
    """Why the tracking middleware stops a run before it starts."""

    PAUSED = "paused"
    DELIVERY_CAP = "delivery_cap"
    EXPIRED = "expired"


@dataclass(slots=True)
class RunGate:
    """The tracking middleware's decision for one message, and what the run saw.

    Attributes:
        task_name: The message's task; a task called inside another's run
            does not take its gate.
        skip: Set when the run must not start.
        skipped_disabled: Set by the run when its module's kill switch is off.
    """

    task_name: str
    skip: SkipReason | None = None
    skipped_disabled: bool = False


# taskiq 0.13 runs a message's `pre_execute`, the task and `post_execute` in
# one coroutine (receiver.py `callback` awaits `run_task`, which awaits the
# task), so a value set in `pre_execute` is visible in `run` below.
_run_gate: ContextVar[RunGate | None] = ContextVar("task_run_gate", default=None)


def open_run_gate(gate: RunGate) -> Token[RunGate | None]:
    """Make `gate` the current message's gate; returns its reset token."""
    return _run_gate.set(gate)


def close_run_gate(token: Token[RunGate | None]) -> None:
    """Restore the gate that was current before `open_run_gate`."""
    _run_gate.reset(token)


def _gate_of(task_name: str) -> RunGate | None:
    gate = _run_gate.get()
    return gate if gate is not None and gate.task_name == task_name else None


def label_seconds(labels: Mapping[str, Any], name: str) -> float | None:
    """A numeric label as float; None when it is missing or not a number.

    Labels arrive as strings after the message's JSON round trip.
    """
    value = labels.get(name)
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(str(value))
    except ValueError:
        return None


def with_deadline(labels: Mapping[str, Any], now: float) -> dict[str, Any]:
    """`labels` with a fresh deadline: `now` plus the task's `max_age_seconds`.

    Set by the relay when it sends a message (an outbox message or an admin
    dispatch); a run past it is dead-lettered as `expired`.

    Args:
        labels: The task's labels, with the message's own on top.
        now: The current Unix time.

    Returns:
        A copy of `labels` with `DEADLINE_LABEL` as whole seconds.
    """
    max_age = label_seconds(labels, MAX_AGE_LABEL) or DEFAULT_TASK_MAX_AGE_SECONDS
    return {**labels, DEADLINE_LABEL: int(now + max_age)}


def task[**P, R](
    task_name: str | None = None,
    **labels: object,
) -> Callable[
    [Callable[P, Coroutine[Any, Any, R]]],
    AsyncTaskiqDecoratedTask[P, Coroutine[Any, Any, R | None]],
]:
    """Declare a background task: `@task(task_name="area.action")`.

    taskiq's shared task decorator around a wrapper that replaces database
    errors by `task_database_error(exc)`; other exceptions pass unchanged.
    While the kill switch of the task's module is off, or the worker's
    tracking middleware stopped the message (paused, delivery cap, past its
    deadline), a run does nothing and returns None. A module subscribes the
    task to an outbox topic (`Subscription`); services publish the topic
    instead of calling `kiq()` (documentation/outbox.md).

    Args:
        task_name: The task's name in messages; renaming it strands queued
            messages.
        **labels: taskiq labels, for example `retry_on_error=True` or
            `schedule=[{"cron": "*/5 * * * *"}]`. `timeout` (seconds, default
            `DEFAULT_TASK_TIMEOUT_SECONDS`) and `max_age_seconds` (default
            `DEFAULT_TASK_MAX_AGE_SECONDS`) are set unless given. A task
            may return a `dict[str, int]` of counts; the run record keeps it.

    Returns:
        The decorator.
    """

    def decorate(
        func: Callable[P, Coroutine[Any, Any, R]],
    ) -> AsyncTaskiqDecoratedTask[P, Coroutine[Any, Any, R | None]]:
        # `wraps` keeps the signature, so `TaskiqDepends` parameters and the
        # typing of `kiq()` work as without the wrapper.
        @functools.wraps(func)
        async def run(*args: P.args, **kwargs: P.kwargs) -> R | None:
            gate = _gate_of(name)
            if gate is not None and gate.skip is not None:
                # A paused cron task skips every tick; that is no warning.
                log = logger.info if gate.skip is SkipReason.PAUSED else logger.warning
                log("task.skipped", task_name=name, reason=gate.skip.value)
                return None
            if _gate.allows is not None and not _gate.allows(name):
                # The message is gone: a switched-off module drops its work.
                TASKS_SKIPPED.labels(task_name=name).inc()
                logger.warning("task.skipped_module_disabled", task_name=name)
                if gate is not None:
                    gate.skipped_disabled = True
                return None
            try:
                return await func(*args, **kwargs)
            except (DBAPIError, psycopg.Error) as exc:
                error = task_database_error(exc)
            # Raised outside the handler, so the replacement has no
            # `__context__` that a traceback could print.
            raise error

        decorated: AsyncTaskiqDecoratedTask[P, Coroutine[Any, Any, R | None]] = (
            async_shared_broker.task(
                task_name,
                **{
                    TIMEOUT_LABEL: DEFAULT_TASK_TIMEOUT_SECONDS,
                    MAX_AGE_LABEL: DEFAULT_TASK_MAX_AGE_SECONDS,
                    **labels,
                },
            )(run)
        )
        name = decorated.task_name
        return decorated

    return decorate


class ReconnectingStreamBroker(RedisStreamBroker):
    """`RedisStreamBroker` that deletes acknowledged entries and survives outages.

    taskiq-redis 1.2.4 only acknowledges (task arguments stay in the stream)
    and lets every redis-py error end `listen` (the worker process restarts).
    """

    @override
    def _ack_generator(self, id: str, queue_name: str) -> Callable[[], Awaitable[None]]:
        # taskiq-redis builds the ack of every message here, for newly read
        # and for reclaimed (XAUTOCLAIM) entries alike, and passes `id=` as a
        # keyword, so the parameter keeps its name. Redis 7 has no XACKDEL,
        # so XACK and XDEL run in one MULTI/EXEC transaction.
        async def _ack() -> None:
            async with (
                Redis(connection_pool=self.connection_pool) as redis_conn,
                redis_conn.pipeline(transaction=True) as pipe,
            ):
                pipe.xack(queue_name, self.consumer_group_name, id)
                pipe.xdel(queue_name, id)
                await pipe.execute()

        return _ack

    async def listen(self) -> AsyncGenerator[AckableMessage]:
        """Yield stream messages; wait and resume while Redis is unreachable.

        Raises:
            redis.exceptions.AuthenticationError: Wrong credentials do not
                pass by waiting.
            redis.exceptions.ResponseError: Any other Redis error reply than
                a missing consumer group.
        """
        failures = 0
        outage_started = 0.0
        while True:
            try:
                # A Redis that lost its data (restart, FLUSHALL) has no
                # consumer group any more; declaring it again is a no-op
                # otherwise.
                await self._declare_consumer_group()
                if failures:
                    logger.info(
                        "taskiq.broker_reconnected",
                        consecutive_failures=failures,
                        outage_seconds=round(time.monotonic() - outage_started, 1),
                    )
                    failures = 0
                async for message in super().listen():
                    yield message
            except redis.exceptions.AuthenticationError:
                raise
            except (
                redis.exceptions.ConnectionError,
                redis.exceptions.TimeoutError,
                redis.exceptions.ResponseError,
            ) as exc:
                # A missing group is reported as "NOGROUP ..." by XREADGROUP
                # and wrapped as "Command # 2 (XAUTOCLAIM ...) of pipeline
                # caused error: ('NOGROUP ...',)" by redis-py's pipeline.
                if isinstance(
                    exc, redis.exceptions.ResponseError
                ) and "NOGROUP " not in str(exc):
                    raise
                if not failures:
                    outage_started = time.monotonic()
                failures += 1
                logger.warning(
                    "taskiq.broker_unavailable",
                    error_type=type(exc).__name__,
                    consecutive_failures=failures,
                    outage_seconds=round(time.monotonic() - outage_started, 1),
                    retry_in_seconds=BROKER_RECONNECT_SECONDS,
                )
                await asyncio.sleep(BROKER_RECONNECT_SECONDS)


async def configure_worker_logging(_state: TaskiqState) -> None:
    """Set up logging per worker (`WORKER_STARTUP`) or scheduler (`CLIENT_STARTUP`)."""
    setup_logging(get_settings())


_STATE_ENGINE = "db_engine"
_STATE_SESSION_FACTORY = "db_session_factory"


async def open_task_db(state: TaskiqState) -> None:
    """Open the database for the tasks of a worker process (`WORKER_STARTUP`).

    One pool per worker process, built like the API's; fails at startup like
    the API when the database is unreachable.
    """
    settings = get_settings()
    ensure_supported_event_loop()
    engine = build_engine(settings)
    try:
        await init_db(engine, settings)
    except BaseException:
        await engine.dispose()
        raise
    state[_STATE_ENGINE] = engine
    state[_STATE_SESSION_FACTORY] = create_session_factory(engine)


async def close_task_db(state: TaskiqState) -> None:
    """Dispose the worker's engine (`WORKER_SHUTDOWN`)."""
    state.pop(_STATE_SESSION_FACTORY, None)
    engine = state.pop(_STATE_ENGINE, None)
    if engine is not None:
        await close_db(engine)


def add_task_db_hooks(broker: AsyncBroker) -> None:
    """Open the task database at `WORKER_STARTUP`, close it at `WORKER_SHUTDOWN`.

    Args:
        broker: A broker whose tasks use `TaskDbSession`.
    """
    broker.add_event_handler(TaskiqEvents.WORKER_STARTUP, open_task_db)
    broker.add_event_handler(TaskiqEvents.WORKER_SHUTDOWN, close_task_db)


# A context manager, not a bare async generator: taskiq-dependencies 1.5.7
# throws a task's error into generator dependencies with the three-argument
# `athrow()` (deprecated since Python 3.12) and logs whatever comes back out,
# message included (taskiq_dependencies/ctx.py, `close`). It passes the error
# to a context manager's `__aexit__`, and contextlib re-raises nothing.
@asynccontextmanager
async def get_task_db(
    state: Annotated[TaskiqState, TaskiqDepends()],
) -> AsyncGenerator[AsyncSession]:
    """Provide a session from the worker's session factory for one task run.

    Closing the session rolls back a transaction the task left open.

    Raises:
        RuntimeError: The process is not a worker (no `WORKER_STARTUP`).
    """
    async with task_session_factory(state)() as session:
        yield session


def task_session_factory(state: TaskiqState) -> async_sessionmaker[AsyncSession]:
    """The worker's session factory, opened by `open_task_db`.

    Raises:
        RuntimeError: The process is not a worker (no `WORKER_STARTUP`).
    """
    session_factory: async_sessionmaker[AsyncSession] | None = state.get(
        _STATE_SESSION_FACTORY
    )
    if session_factory is None:
        raise RuntimeError(
            "TaskDbSession needs a worker process: the database is opened at "
            "WORKER_STARTUP."
        )
    return session_factory


TaskDbSession = Annotated[AsyncSession, TaskiqDepends(get_task_db)]
"""A task's database session: `db: TaskDbSession = TaskiqDepends()`.

The default only lets `kiq()` type-check without it; the annotation wins.
"""


def build_broker(settings: Settings) -> AsyncBroker:
    """Build the Redis stream broker and result backend; opens no connection.

    This is the broker of the API process: it enqueues and has no
    middleware. The worker adds its middlewares in `build_worker_broker`.

    Args:
        settings: Process settings with the `TASKIQ_*` URLs.

    Returns:
        The broker, with the worker hooks for logging and the task database
        registered; only a worker process fires them.
    """
    broker = ReconnectingStreamBroker(
        settings.TASKIQ_BROKER_URL,
        queue_name=TASK_STREAM,
        # A new group starts at the first entry. With taskiq-redis' default
        # `$`, entries added before the group exists (for example after
        # Redis lost its data) would never be delivered.
        consumer_id="0",
        consumer_group_name=TASK_CONSUMER_GROUP,
        xread_block=XREAD_BLOCK_MS,
        maxlen=TASK_STREAM_MAXLEN,
        approximate=True,
        idle_timeout=REDELIVERY_IDLE_MS,
        socket_timeout=REDIS_SOCKET_TIMEOUT_SECONDS,
    ).with_result_backend(
        RedisAsyncResultBackend(
            settings.TASKIQ_RESULT_BACKEND_URL,
            result_ex_time=TASK_RESULT_TTL_SECONDS,
            # JSON instead of the default pickle: reading a pickled result
            # lets anyone who can write to Redis run code. Errors are stored
            # as type, module and arguments (taskiq `ExceptionRepr`).
            serializer=JSONSerializer(),
        )
    )
    broker.add_event_handler(TaskiqEvents.WORKER_STARTUP, configure_worker_logging)
    add_task_db_hooks(broker)
    return broker


def retry_schedule_ttl(schedule: ScheduledTask, now: float) -> int:
    """Seconds a retry schedule's keys live: past its deadline plus the grace.

    A message the relay never sent has no deadline; its age then counts from
    now (the task's `max_age_seconds`).
    """
    deadline = label_seconds(schedule.labels, DEADLINE_LABEL)
    if deadline is None:
        max_age = label_seconds(schedule.labels, MAX_AGE_LABEL)
        deadline = now + (max_age or DEFAULT_TASK_MAX_AGE_SECONDS)
    return max(int(deadline - now), 0) + RETRY_SCHEDULE_GRACE_SECONDS


def renewed_schedule(schedule: ScheduledTask, now: float) -> ScheduledTask:
    """An overdue retry under a new id, with a deadline if it had none.

    The deadline is fixed at the first renewal, so the keys' expiry
    (`retry_schedule_ttl`) stops moving and a retry that is never sent
    expires instead of being renewed every minute.
    """
    labels = schedule.labels
    if DEADLINE_LABEL not in labels:
        labels = with_deadline(labels, now)
    return schedule.model_copy(
        update={"schedule_id": uuid.uuid4().hex, "labels": labels}
    )


def overdue_before(now: dt.datetime) -> dt.datetime:
    """Time keys before this minute were due in an earlier schedule update.

    A one-off schedule still stored under such a key was returned by an
    earlier `get_schedules` and not sent (a failed send) or the scheduler
    was down.
    """
    return now.replace(second=0, microsecond=0) - dt.timedelta(minutes=1)


def _text(value: bytes | str) -> str:
    return value.decode() if isinstance(value, bytes) else value


def _bytes(value: bytes | str) -> bytes:
    return value.encode() if isinstance(value, str) else value


class OverdueListScheduleSource(ListRedisScheduleSource):
    """The retry schedules, with expiring keys, overdue resends and presence.

    * Each schedule's keys expire `retry_schedule_ttl` after it is added, so
      Redis does not keep retries of long-dead messages.
    * taskiq's scheduler loop remembers a sent one-off schedule by id
      (`SchedulerLoop.time_tasks_last_run`, taskiq 0.13 cli/scheduler/run.py)
      and never sends that id again while the source still returns it, so a
      failed send is lost until a restart. An overdue schedule is stored
      again under a new id, which the loop sends at its next update.
    * Every `get_schedules` (the scheduler's update, once a minute) writes
      this scheduler's presence key.
    """

    _instance_id: str | None = None

    @override
    async def add_schedule(self, schedule: ScheduledTask) -> None:
        await super().add_schedule(schedule)
        if schedule.time is None:
            return
        ttl = retry_schedule_ttl(schedule, time.time())
        async with Redis(connection_pool=self._connection_pool) as redis_conn:
            pipe = redis_conn.pipeline(transaction=False)
            pipe.expire(self._get_data_key(schedule.schedule_id), ttl)
            # The time list holds several schedules: set an expiry once, then
            # only lengthen it (EXPIRE GT treats "no expiry" as infinite).
            time_key = self._get_time_key(schedule.time)
            pipe.expire(time_key, ttl, nx=True)
            pipe.expire(time_key, ttl, gt=True)
            await pipe.execute()

    @override
    async def get_schedules(self) -> list[ScheduledTask]:
        await self._renew_overdue()
        await self._write_presence()
        return await super().get_schedules()

    async def _renew_overdue(self) -> None:
        cutoff = overdue_before(dt.datetime.now(dt.UTC))
        async with Redis(connection_pool=self._connection_pool) as redis_conn:
            async for raw_key in redis_conn.scan_iter(f"{self._prefix}:time:*"):
                key = _text(raw_key)
                key_time = self._parse_time_key(key)
                if key_time is None or key_time >= cutoff:
                    continue
                for raw_id in await redis_conn.lrange(key, 0, -1):
                    schedule_id = _text(raw_id)
                    raw = await redis_conn.getdel(self._get_data_key(schedule_id))
                    await redis_conn.lrem(key, 0, schedule_id)
                    if raw is None:
                        continue
                    schedule = ScheduledTask.model_validate(
                        self._serializer.loadb(_bytes(raw))
                    )
                    await self.add_schedule(renewed_schedule(schedule, time.time()))
                    logger.warning(
                        "taskiq.retry_schedule_renewed", task_name=schedule.task_name
                    )

    async def _write_presence(self) -> None:
        if self._instance_id is None:
            self._instance_id = f"{socket.gethostname()}:{os.getpid()}"
        payload = json.dumps(
            {
                "id": self._instance_id,
                "last_tick_at": dt.datetime.now(dt.UTC).isoformat(),
            }
        )
        try:
            async with Redis(connection_pool=self._connection_pool) as redis_conn:
                await redis_conn.set(
                    f"{SCHEDULER_PRESENCE_PREFIX}:{self._instance_id}",
                    payload,
                    ex=SCHEDULER_PRESENCE_TTL_SECONDS,
                )
        except redis.exceptions.RedisError as exc:
            logger.warning(
                "taskiq.scheduler_presence_failed", error_type=type(exc).__name__
            )


def build_retry_source(settings: Settings) -> OverdueListScheduleSource:
    """Build the Redis schedule source that holds delayed retries.

    The worker's retry middleware writes to it, the scheduler reads it.

    Args:
        settings: Process settings with `TASKIQ_BROKER_URL`.

    Returns:
        The schedule source; opens no connection.
    """
    # JSON instead of the default pickle: the scheduler loads these values,
    # and unpickling lets anyone who can write to Redis run code.
    return OverdueListScheduleSource(
        settings.TASKIQ_BROKER_URL,
        prefix=RETRY_SCHEDULE_PREFIX,
        serializer=JSONSerializer(),
    )


def build_retry_middleware(
    settings: Settings, retry_source: ScheduleSource
) -> SmartRetryMiddleware:
    """Build the middleware that retries tasks failing with a transient error.

    Transient are `TransientTaskError` and `TimeoutError` (a run past its
    `timeout` label). Only tasks labelled `retry_on_error=True`; a retry is
    a one-off schedule in `retry_source` (without one taskiq would re-send
    at once with a `delay` label the Redis brokers ignore).

    Args:
        settings: Process settings with `TASKIQ_RETRY_COUNT` and
            `TASKIQ_RETRY_DELAY_SECONDS`.
        retry_source: Where delayed retries are stored (`build_retry_source`).

    Returns:
        The retry middleware.
    """
    return SmartRetryMiddleware(
        # taskiq counts the first run: `max_retries=3` means two retries.
        default_retry_count=settings.TASKIQ_RETRY_COUNT + 1,
        default_delay=settings.TASKIQ_RETRY_DELAY_SECONDS,
        # Adds up to one second, so retries of tasks that failed together do
        # not reach the recovering server in the same instant.
        use_jitter=True,
        schedule_source=retry_source,
        types_of_exceptions=TRANSIENT_ERRORS,
    )


def build_worker_broker(
    settings: Settings,
    retry_source: ScheduleSource,
    metrics_dir: Path,
    *,
    tracking: TaskiqMiddleware,
) -> AsyncBroker:
    """Build the worker's broker: `build_broker` plus tracking, retries and metrics.

    Only the worker may call this: building `PrometheusMiddleware` would
    switch an API process's `/metrics` to multiprocess mode. See
    documentation/monitoring.md#worker-metrics.

    Args:
        settings: Process settings with the `TASKIQ_*` values.
        retry_source: Where delayed retries are stored (`build_retry_source`).
        metrics_dir: prometheus_client's multiprocess directory.
        tracking: The job tracking middleware (`app.core.jobs`), which this
            file cannot import.

    Returns:
        The broker with the tracking, retry and Prometheus middlewares, and
        the logging hook for the scheduler process as well.
    """
    broker = build_broker(settings)
    # The scheduler builds this broker too, but it is not a worker process,
    # so it fires CLIENT_STARTUP. Without logging set up there, taskiq's
    # kicker would log task arguments at DEBUG (taskiq/kicker.py, `kiq`).
    broker.add_event_handler(TaskiqEvents.CLIENT_STARTUP, configure_worker_logging)
    # Tracking first: taskiq calls `pre_execute` in this order, so the
    # delivery is counted and the run gated before anything else. Every
    # `on_error` runs inside `run_task`, before any `post_execute`
    # (receiver.py), so its `post_execute` sees the retry decision.
    broker.add_middlewares(
        tracking,
        build_retry_middleware(settings, retry_source),
        PrometheusMiddleware(
            metrics_path=metrics_dir,
            server_port=settings.TASKIQ_METRICS_PORT,
            # taskiq's default is 0.0.0.0, every interface.
            server_addr=settings.TASKIQ_METRICS_HOST,
        ),
    )
    return broker


def build_scheduler(
    broker: AsyncBroker, retry_source: ScheduleSource
) -> TaskiqScheduler:
    """Build the scheduler for the `schedule` labels and the delayed retries.

    Args:
        broker: The broker that receives the scheduled tasks.
        retry_source: The schedule source of the worker's retry middleware.

    Returns:
        A scheduler that sends the due cron tasks of the shared tasks and the
        due retries through `broker`.
    """
    # LabelScheduleSource skips every task whose `task.broker` is not the
    # source's broker (taskiq 0.13, schedule_sources/label_based.py), and a
    # shared task's broker is `async_shared_broker`. The scheduler itself
    # kicks through `broker` (scheduler.py, `on_ready`).
    return TaskiqScheduler(
        broker=broker,
        sources=[LabelScheduleSource(async_shared_broker), retry_source],
    )


@task(
    task_name="maintenance.taskiq_heartbeat",
    schedule=[{"cron": "*/5 * * * *"}],
)
async def taskiq_heartbeat() -> None:
    """Emit a periodic heartbeat log so scheduler and worker liveness is visible."""
    logger.info("taskiq.heartbeat")
