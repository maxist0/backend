"""The worker's job tracking middleware: run records, dead letters, the run gate.

Worker only, like the retry and Prometheus middlewares: `app.worker` passes
it to `build_worker_broker`, which registers it first. Design: ADR 0035.
"""

import json
import time
import uuid
from collections.abc import Mapping
from contextvars import ContextVar, Token
from dataclasses import dataclass
from datetime import datetime
from typing import Any, override

import redis.asyncio as redis
import structlog
from prometheus_client import Counter
from taskiq import TaskiqMessage, TaskiqMiddleware, TaskiqResult
from taskiq.exceptions import NoResultError

from app.core.audit.models import CORE_EVENT_PREFIX
from app.core.database import utcnow
from app.core.errors import log_unexpected_error
from app.core.jobs.models import (
    DeadLetter,
    DeadLetterReason,
    JobRun,
    JobRunStatus,
)
from app.core.jobs.pauses import is_paused
from app.core.jobs.presence import RunningTask, WorkerPresence
from app.core.logging import get_logger
from app.core.outbox.publish import MESSAGE_ID_LABEL
from app.core.registry import TASK_MAX_DELIVERIES, Registry
from app.core.runtime.state import RuntimeNotReadyError, runtime_setting
from app.core.tasks import (
    DEADLINE_LABEL,
    DISPATCH_ID_LABEL,
    FORCE_LABEL,
    REQUEST_ID_LABEL,
    TRANSIENT_ERRORS,
    RunGate,
    SkipReason,
    close_run_gate,
    label_seconds,
    open_run_gate,
    task_session_factory,
)

logger = get_logger(__name__)

# `<prefix>:<task id>:<retry number>`: each attempt counts its own deliveries.
DELIVERY_KEY_PREFIX = "jobs:deliveries"
# Far longer than the cap times the redelivery idle time (5 x 10 minutes).
DELIVERY_COUNT_TTL_SECONDS = 86_400
# A summary with more entries is not stored: it is a return value, not counts.
SUMMARY_MAX_ENTRIES = 32
# The labels a dead letter keeps; a replay sends the first two again.
DEAD_LETTER_LABELS = (MESSAGE_ID_LABEL, REQUEST_ID_LABEL, DEADLINE_LABEL)
REPLAY_LABELS = (MESSAGE_ID_LABEL, REQUEST_ID_LABEL)

TASKS_DEAD_LETTERED = Counter(
    "tasks_dead_lettered_total",
    "Task messages moved to the dead letters.",
    ["task_name", "reason"],
)


def decide_skip(
    *,
    deliveries: int | None,
    max_deliveries: int,
    deadline: float | None,
    now: float,
    paused: bool,
    forced: bool,
) -> SkipReason | None:
    """Whether a message must not run, and why.

    The delivery cap comes first, so a crash loop ends whatever else holds;
    a "run now" (`forced`) passes only a pause.

    Args:
        deliveries: How often this attempt was delivered; None if unknown.
        max_deliveries: `core.task_max_deliveries`.
        deadline: The message's deadline as Unix time, if it has one.
        now: The current Unix time.
        paused: Whether the task is paused.
        forced: Whether the message is a "run now".

    Returns:
        The reason to skip, or None to run.
    """
    if deliveries is not None and deliveries > max_deliveries:
        return SkipReason.DELIVERY_CAP
    if deadline is not None and now > deadline:
        return SkipReason.EXPIRED
    if paused and not forced:
        return SkipReason.PAUSED
    return None


_SKIP_OUTCOMES: Mapping[SkipReason, tuple[JobRunStatus, DeadLetterReason | None]] = {
    SkipReason.PAUSED: (JobRunStatus.SKIPPED_PAUSED, None),
    SkipReason.DELIVERY_CAP: (
        JobRunStatus.DEAD_LETTERED,
        DeadLetterReason.DELIVERY_CAP,
    ),
    SkipReason.EXPIRED: (JobRunStatus.DEAD_LETTERED, DeadLetterReason.EXPIRED),
}


def run_outcome(
    gate: RunGate,
    error: BaseException | None,
    final_error: BaseException | None,
    *,
    retry_on_error: bool,
) -> tuple[JobRunStatus, DeadLetterReason | None]:
    """The run's status, and the dead-letter reason if the message failed for good.

    Args:
        gate: The run's gate after the run.
        error: What the task raised, None if it returned.
        final_error: The result's error after every middleware's `on_error`:
            `NoResultError` when the retry middleware scheduled a retry.
        retry_on_error: Whether the task is labelled `retry_on_error`.

    Returns:
        The status and the reason, which is None unless the message is
        moved to the dead letters.
    """
    if gate.skip is not None:
        return _SKIP_OUTCOMES[gate.skip]
    if gate.skipped_disabled:
        return JobRunStatus.SKIPPED_DISABLED, None
    # A task that raises NoResultError itself only asks taskiq to store no
    # result; it did not fail.
    if error is None or isinstance(error, NoResultError):
        return JobRunStatus.SUCCEEDED, None
    if isinstance(final_error, NoResultError):
        return JobRunStatus.RETRYING, None
    exhausted = retry_on_error and isinstance(error, TRANSIENT_ERRORS)
    reason = (
        DeadLetterReason.RETRIES_EXHAUSTED if exhausted else DeadLetterReason.FAILED
    )
    status = (
        JobRunStatus.TIMED_OUT
        if isinstance(error, TimeoutError)
        else JobRunStatus.FAILED
    )
    return status, reason


def task_summary(value: object) -> dict[str, int] | None:
    """`value` if it is a small `dict[str, int]` of counts, else None.

    Booleans are not counts; a task converts a flag with `int(...)`.
    """
    if not isinstance(value, dict) or not value or len(value) > SUMMARY_MAX_ENTRIES:
        return None
    summary: dict[str, int] = {}
    for key, count in value.items():
        if not isinstance(key, str) or type(count) is not int:
            return None
        summary[key] = count
    return summary


def dead_letter_labels(labels: Mapping[str, Any]) -> dict[str, str]:
    """The labels a dead letter keeps (`DEAD_LETTER_LABELS`), as strings."""
    return {name: str(labels[name]) for name in DEAD_LETTER_LABELS if name in labels}


def _is_true(value: object) -> bool:
    """A boolean label; it arrives as a string after the JSON round trip."""
    return str(value).lower() == "true"


def _label_uuid(labels: Mapping[str, Any], name: str) -> uuid.UUID | None:
    value = labels.get(name)
    if value is None:
        return None
    try:
        return uuid.UUID(str(value))
    except ValueError:
        return None


def _json_kwargs(kwargs: Mapping[str, Any]) -> dict[str, object]:
    """The arguments as JSON types; taskiq may have parsed them into objects."""
    value: dict[str, object] = json.loads(json.dumps(dict(kwargs), default=str))
    return value


@dataclass(slots=True)
class _Run:
    gate: RunGate
    gate_token: Token[RunGate | None]
    log_tokens: Mapping[str, Token[Any]]
    started_at: datetime
    started: float
    attempt: int
    delivery: int | None
    error: BaseException | None = None


# Set in `pre_execute`, read in `on_error` and `post_execute`: the same
# coroutine (receiver.py), see `app.core.tasks.RunGate`.
_current: ContextVar[_Run | None] = ContextVar("job_run", default=None)


class JobTrackingMiddleware(TaskiqMiddleware):
    """Counts deliveries, gates runs and writes `job_runs` and `dead_letters`.

    Must be the first middleware (`build_worker_broker`). Its own failures
    (Redis, the database) are logged and never change a task's outcome:
    without a delivery count the cap is not applied, without a record the
    task's result stands.
    """

    def __init__(self, registry: Registry, presence: WorkerPresence) -> None:
        """Track the tasks of `registry`'s modules (and the core's) for `presence`."""
        super().__init__()
        self._registry = registry
        self._presence = presence

    @override
    async def pre_execute(self, message: TaskiqMessage) -> TaskiqMessage:
        try:
            await self._begin(message)
        except Exception as exc:  # noqa: BLE001 - tracking must not stop a run
            log_unexpected_error(
                logger.bind(task_name=message.task_name), "jobs.track_failed", exc
            )
        return message

    async def _begin(self, message: TaskiqMessage) -> None:
        labels = message.labels
        attempt_index = int(label_seconds(labels, "_retries") or 0)
        delivery = await self._count_delivery(message.task_id, attempt_index)
        skip = decide_skip(
            deliveries=delivery,
            max_deliveries=self._max_deliveries(),
            deadline=label_seconds(labels, DEADLINE_LABEL),
            now=time.time(),
            paused=is_paused(message.task_name),
            forced=_is_true(labels.get(FORCE_LABEL)),
        )
        gate = RunGate(task_name=message.task_name, skip=skip)
        context: dict[str, object] = {
            "task_name": message.task_name,
            "task_id": message.task_id,
        }
        if labels.get(REQUEST_ID_LABEL) is not None:
            context["request_id"] = str(labels[REQUEST_ID_LABEL])
        started_at = utcnow()
        self._presence.running[message.task_id] = RunningTask(
            task_name=message.task_name, started_at=started_at
        )
        _current.set(
            _Run(
                gate=gate,
                gate_token=open_run_gate(gate),
                log_tokens=structlog.contextvars.bind_contextvars(**context),
                started_at=started_at,
                started=time.perf_counter(),
                attempt=attempt_index + 1,
                delivery=delivery,
            )
        )

    async def _count_delivery(self, task_id: str, attempt_index: int) -> int | None:
        client = self._presence.client
        if client is None:
            return None
        key = f"{DELIVERY_KEY_PREFIX}:{task_id}:{attempt_index}"
        try:
            async with client.pipeline(transaction=True) as pipe:
                pipe.incr(key)
                pipe.expire(key, DELIVERY_COUNT_TTL_SECONDS)
                count, _ = await pipe.execute()
        except redis.RedisError as exc:
            logger.warning("jobs.delivery_count_failed", error_type=type(exc).__name__)
            return None
        return int(count)

    def _max_deliveries(self) -> int:
        try:
            return runtime_setting(TASK_MAX_DELIVERIES, int)
        except RuntimeNotReadyError:
            default = self._registry.runtime_settings[TASK_MAX_DELIVERIES].default
            return int(default)

    @override
    def on_error(
        self,
        message: TaskiqMessage,
        result: TaskiqResult[Any],
        exception: BaseException,
    ) -> None:
        # Called after the retry middleware's `on_error`, which may already
        # have replaced `result.error`; `exception` is still the task's own.
        run = _current.get()
        if run is not None:
            run.error = exception

    @override
    async def post_execute(
        self, message: TaskiqMessage, result: TaskiqResult[Any]
    ) -> None:
        run = _current.get()
        if run is None:
            return
        try:
            await self._record(message, result, run)
        except Exception as exc:  # noqa: BLE001 - the task's outcome stands
            log_unexpected_error(
                logger.bind(task_name=message.task_name), "jobs.record_failed", exc
            )
        finally:
            self._presence.running.pop(message.task_id, None)
            self._presence.processed += 1
            if result.is_err:
                self._presence.failed += 1
            close_run_gate(run.gate_token)
            structlog.contextvars.reset_contextvars(**run.log_tokens)
            _current.set(None)

    async def _record(
        self, message: TaskiqMessage, result: TaskiqResult[Any], run: _Run
    ) -> None:
        error = run.error or (result.error if result.is_err else None)
        status, reason = run_outcome(
            run.gate,
            error,
            result.error if result.is_err else None,
            retry_on_error=_is_true(message.labels.get("retry_on_error")),
        )
        error_type = (
            type(error).__name__
            if error is not None and status is not JobRunStatus.SUCCEEDED
            else None
        )
        # Read in `pre_execute`: the retry middleware's kicker shares the
        # message's labels dict and raises `_retries` in it (taskiq 0.13,
        # smart_retry_middleware.py `with_labels`).
        attempt = run.attempt
        request_id = message.labels.get(REQUEST_ID_LABEL)
        async with task_session_factory(self.broker.state)() as db:
            db.add(
                JobRun(
                    task_id=message.task_id,
                    task_name=message.task_name,
                    module=self._registry.task_modules.get(
                        message.task_name, CORE_EVENT_PREFIX
                    ),
                    status=status,
                    attempt=attempt,
                    delivery=run.delivery,
                    outbox_message_id=_label_uuid(message.labels, MESSAGE_ID_LABEL),
                    dispatch_id=_label_uuid(message.labels, DISPATCH_ID_LABEL),
                    request_id=str(request_id) if request_id is not None else None,
                    worker_id=self._presence.worker_id,
                    started_at=run.started_at,
                    finished_at=utcnow(),
                    duration_ms=int((time.perf_counter() - run.started) * 1000),
                    error_type=error_type,
                    summary=(
                        task_summary(result.return_value)
                        if status is JobRunStatus.SUCCEEDED
                        else None
                    ),
                )
            )
            if reason is not None:
                db.add(
                    DeadLetter(
                        task_id=message.task_id,
                        task_name=message.task_name,
                        kwargs=_json_kwargs(message.kwargs),
                        labels=dead_letter_labels(message.labels),
                        reason=reason,
                        error_type=error_type,
                        attempts=attempt,
                    )
                )
            await db.commit()
        if reason is not None:
            TASKS_DEAD_LETTERED.labels(
                task_name=message.task_name, reason=reason.value
            ).inc()
            logger.warning("jobs.dead_lettered", reason=reason.value, attempt=attempt)
