"""Job tracking without Redis or PostgreSQL: decisions, the run gate, the order.

The middleware runs on an inline in-memory broker with the worker's
middleware order; its database writes go to a stand-in session.
"""

import uuid
from collections.abc import Callable, Coroutine
from datetime import UTC, datetime, timedelta
from types import ModuleType
from typing import Any, Self, override

import pytest
import structlog
from fastapi import APIRouter
from taskiq import InMemoryBroker, ScheduledTask, ScheduleSource
from taskiq.exceptions import NoResultError

import app.core.tasks as app_tasks
from app.core import (
    AdminContribution,
    AdminNavItem,
    Module,
    Permission,
    TransientTaskError,
    task,
)
from app.core.config import get_settings
from app.core.jobs import (
    DeadLetter,
    DeadLetterReason,
    JobRun,
    JobRunStatus,
    JobTrackingMiddleware,
    WorkerPresence,
    dead_letter_labels,
    decide_skip,
    is_paused,
    run_outcome,
    set_pauses,
    task_summary,
    tracking,
)
from app.core.outbox import MESSAGE_ID_LABEL
from app.core.registry import RegistryError, build_registry
from app.core.tasks import (
    DEADLINE_LABEL,
    FORCE_LABEL,
    REQUEST_ID_LABEL,
    RunGate,
    SkipReason,
    label_seconds,
    overdue_before,
    renewed_schedule,
    retry_schedule_ttl,
    with_deadline,
)
from tests.helpers import run_async


class TestDecideSkip:
    def _decide(self, **overrides: float | bool | None) -> SkipReason | None:
        values: dict[str, Any] = {
            "deliveries": 1,
            "max_deliveries": 5,
            "deadline": None,
            "now": 1_000.0,
            "paused": False,
            "forced": False,
        } | overrides
        return decide_skip(**values)

    def test_a_normal_message_runs(self) -> None:
        assert self._decide() is None

    def test_the_cap_allows_exactly_max_deliveries(self) -> None:
        assert self._decide(deliveries=5) is None
        assert self._decide(deliveries=6) is SkipReason.DELIVERY_CAP

    def test_an_unknown_count_never_caps(self) -> None:
        assert self._decide(deliveries=None) is None

    def test_past_the_deadline_is_expired(self) -> None:
        assert self._decide(deadline=999.0) is SkipReason.EXPIRED
        assert self._decide(deadline=1_000.0) is None

    def test_a_pause_skips_unless_forced(self) -> None:
        assert self._decide(paused=True) is SkipReason.PAUSED
        assert self._decide(paused=True, forced=True) is None

    def test_the_cap_comes_first_and_force_passes_only_a_pause(self) -> None:
        assert (
            self._decide(deliveries=9, deadline=1.0, paused=True, forced=True)
            is SkipReason.DELIVERY_CAP
        )
        assert self._decide(deadline=1.0, forced=True) is SkipReason.EXPIRED


class TestRunOutcome:
    def _outcome(
        self,
        error: BaseException | None,
        final: BaseException | None = None,
        *,
        gate: RunGate | None = None,
        retry: bool = True,
    ) -> tuple[JobRunStatus, DeadLetterReason | None]:
        return run_outcome(
            gate or RunGate(task_name="probe"),
            error,
            final if final is not None else error,
            retry_on_error=retry,
        )

    @pytest.mark.parametrize(
        ("skip", "expected"),
        [
            (SkipReason.PAUSED, (JobRunStatus.SKIPPED_PAUSED, None)),
            (
                SkipReason.DELIVERY_CAP,
                (JobRunStatus.DEAD_LETTERED, DeadLetterReason.DELIVERY_CAP),
            ),
            (
                SkipReason.EXPIRED,
                (JobRunStatus.DEAD_LETTERED, DeadLetterReason.EXPIRED),
            ),
        ],
    )
    def test_skips(
        self,
        skip: SkipReason,
        expected: tuple[JobRunStatus, DeadLetterReason | None],
    ) -> None:
        assert self._outcome(None, gate=RunGate("probe", skip=skip)) == expected

    def test_a_switched_off_module(self) -> None:
        gate = RunGate("probe", skipped_disabled=True)

        assert self._outcome(None, gate=gate) == (JobRunStatus.SKIPPED_DISABLED, None)

    def test_success(self) -> None:
        assert self._outcome(None) == (JobRunStatus.SUCCEEDED, None)
        assert self._outcome(NoResultError()) == (JobRunStatus.SUCCEEDED, None)

    def test_a_scheduled_retry(self) -> None:
        outcome = self._outcome(TransientTaskError(), NoResultError())

        assert outcome == (JobRunStatus.RETRYING, None)

    def test_retries_exhausted_only_for_retried_transient_errors(self) -> None:
        exhausted = (JobRunStatus.FAILED, DeadLetterReason.RETRIES_EXHAUSTED)
        failed = (JobRunStatus.FAILED, DeadLetterReason.FAILED)

        assert self._outcome(TransientTaskError()) == exhausted
        assert self._outcome(TransientTaskError(), retry=False) == failed
        assert self._outcome(RuntimeError("bug")) == failed

    def test_a_final_timeout(self) -> None:
        assert self._outcome(TimeoutError()) == (
            JobRunStatus.TIMED_OUT,
            DeadLetterReason.RETRIES_EXHAUSTED,
        )


class TestSummary:
    def test_counts_are_kept(self) -> None:
        assert task_summary({"deleted": 3, "capped": 0}) == {"deleted": 3, "capped": 0}

    @pytest.mark.parametrize(
        "value",
        [
            None,
            {},
            [1, 2],
            {"deleted": True},
            {"deleted": "3"},
            {"deleted": 1.5},
            {1: 2},
            {f"k{i}": i for i in range(tracking.SUMMARY_MAX_ENTRIES + 1)},
        ],
        ids=["none", "empty", "list", "bool", "str", "float", "int-key", "too-many"],
    )
    def test_anything_else_is_dropped(self, value: object) -> None:
        assert task_summary(value) is None


def test_dead_letter_labels_keep_only_the_listed_ones() -> None:
    labels = {
        MESSAGE_ID_LABEL: uuid.UUID(int=1),
        REQUEST_ID_LABEL: "req-1",
        DEADLINE_LABEL: 123,
        "retry_on_error": True,
        "_retries": 2,
    }

    assert dead_letter_labels(labels) == {
        MESSAGE_ID_LABEL: str(uuid.UUID(int=1)),
        REQUEST_ID_LABEL: "req-1",
        DEADLINE_LABEL: "123",
    }


class TestLabelsAndSchedules:
    def test_numeric_labels_survive_the_json_round_trip(self) -> None:
        assert label_seconds({"timeout": "300"}, "timeout") == 300.0
        assert label_seconds({"timeout": 30}, "timeout") == 30.0
        assert label_seconds({"timeout": True}, "timeout") is None
        assert label_seconds({"timeout": "soon"}, "timeout") is None
        assert label_seconds({}, "timeout") is None

    def test_the_deadline_follows_max_age(self) -> None:
        labels = with_deadline({"max_age_seconds": "60", "x": 1}, 1_000.4)

        assert labels == {"max_age_seconds": "60", "x": 1, DEADLINE_LABEL: 1_060}

    def test_without_max_age_the_core_default_applies(self) -> None:
        labels = with_deadline({}, 0.0)

        assert labels[DEADLINE_LABEL] == app_tasks.DEFAULT_TASK_MAX_AGE_SECONDS

    def test_a_retry_schedule_lives_past_its_deadline(self) -> None:
        grace = app_tasks.RETRY_SCHEDULE_GRACE_SECONDS
        schedule = ScheduledTask(
            task_name="probe",
            labels={DEADLINE_LABEL: "1600"},
            args=[],
            kwargs={},
            time=datetime(2026, 1, 1, tzinfo=UTC),
        )

        assert retry_schedule_ttl(schedule, 1_000.0) == 600 + grace
        # Past the deadline already: only the grace remains.
        assert retry_schedule_ttl(schedule, 5_000.0) == grace

    def test_a_retry_schedule_without_deadline_counts_its_max_age(self) -> None:
        schedule = ScheduledTask(
            task_name="probe",
            labels={"max_age_seconds": 120},
            args=[],
            kwargs={},
            time=datetime(2026, 1, 1, tzinfo=UTC),
        )

        assert (
            retry_schedule_ttl(schedule, 0.0)
            == 120 + app_tasks.RETRY_SCHEDULE_GRACE_SECONDS
        )

    def test_a_renewed_retry_gets_a_fixed_deadline(self) -> None:
        schedule = ScheduledTask(
            task_name="probe",
            labels={"max_age_seconds": 120},
            args=[],
            kwargs={},
            time=datetime(2026, 1, 1, tzinfo=UTC),
            schedule_id="old",
        )

        first = renewed_schedule(schedule, 1_000.0)
        # A later renewal keeps the deadline, so the expiry stops moving.
        second = renewed_schedule(first, 5_000.0)

        assert first.schedule_id != "old"
        assert first.labels[DEADLINE_LABEL] == 1_120
        assert second.labels[DEADLINE_LABEL] == 1_120
        assert second.schedule_id != first.schedule_id
        assert retry_schedule_ttl(second, 5_000.0) == (
            app_tasks.RETRY_SCHEDULE_GRACE_SECONDS
        )

    def test_overdue_means_due_before_the_previous_minute(self) -> None:
        now = datetime(2026, 1, 1, 12, 2, 41, tzinfo=UTC)

        assert overdue_before(now) == datetime(2026, 1, 1, 12, 1, tzinfo=UTC)

    def test_timeouts_count_as_transient(self) -> None:
        middleware = app_tasks.build_retry_middleware(
            get_settings(), _RecordingSource()
        )

        assert TimeoutError in tuple(middleware.types_of_exceptions or ())
        assert TransientTaskError in tuple(middleware.types_of_exceptions or ())


class TestPauses:
    def test_a_pause_ends_at_until(self) -> None:
        now = datetime(2026, 1, 1, tzinfo=UTC)
        set_pauses({"a": None, "b": now + timedelta(minutes=1), "c": now})
        try:
            assert is_paused("a", now)
            assert is_paused("b", now)
            assert not is_paused("c", now)
            assert not is_paused("d", now)
        finally:
            set_pauses({})


class _RecordingSource(ScheduleSource):
    def __init__(self) -> None:
        self.added: list[ScheduledTask] = []

    async def get_schedules(self) -> list[ScheduledTask]:
        return list(self.added)

    async def add_schedule(self, schedule: ScheduledTask) -> None:
        self.added.append(schedule)


class _Session:
    """Stands in for a session: keeps what the middleware adds."""

    def __init__(self, rows: list[object]) -> None:
        self.rows = rows

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    def add(self, row: object) -> None:
        self.rows.append(row)

    async def commit(self) -> None:
        return None


class _CountingMiddleware(JobTrackingMiddleware):
    """The middleware with a fixed delivery count instead of Redis."""

    deliveries: int | None = None

    @override
    async def _count_delivery(self, task_id: str, attempt_index: int) -> int | None:
        return self.deliveries


# Any: the send and yield types of a probe's coroutine.
type _Probe = Callable[..., Coroutine[Any, Any, object]]


class TestMiddlewareInTheWorkerOrder:
    """`build_worker_broker`'s order: tracking first, then the retries."""

    @pytest.fixture(autouse=True)
    def _session(self, monkeypatch: pytest.MonkeyPatch) -> list[object]:
        self.rows: list[object] = []
        monkeypatch.setattr(
            tracking, "task_session_factory", lambda _state: lambda: _Session(self.rows)
        )
        return self.rows

    def _run(
        self,
        func: _Probe,
        *,
        labels: dict[str, Any] | None = None,
        deliveries: int | None = None,
        **kwargs: object,
    ) -> _RecordingSource:
        source = _RecordingSource()
        broker = InMemoryBroker(await_inplace=True)
        middleware = _CountingMiddleware(build_registry([]), WorkerPresence("1.0"))
        middleware.deliveries = deliveries
        broker.add_middlewares(
            middleware, app_tasks.build_retry_middleware(get_settings(), source)
        )
        name = func.__name__  # ty: ignore[missing-attribute]  # every probe is a function
        decorated = task(task_name=f"jobs_probe.{name}", retry_on_error=True)(func)

        async def _scenario() -> None:
            await broker.startup()
            try:
                kicker = decorated.kicker().with_broker(broker)
                if labels:
                    kicker = kicker.with_labels(**labels)
                await kicker.kiq(**kwargs)
            finally:
                await broker.shutdown()

        run_async(_scenario())
        return source

    def _of[T](self, kind: type[T]) -> list[T]:
        return [row for row in self.rows if isinstance(row, kind)]

    def test_a_retry_is_recorded_as_retrying_without_dead_letter(self) -> None:
        async def flaky() -> None:
            raise TransientTaskError

        source = self._run(flaky)

        [run] = self._of(JobRun)
        assert run.status is JobRunStatus.RETRYING
        assert run.error_type == "TransientTaskError"
        assert run.attempt == 1
        assert self._of(DeadLetter) == []
        assert len(source.added) == 1

    def test_the_last_retry_is_a_dead_letter_with_its_arguments(self) -> None:
        async def flaky(user_id: str) -> None:  # noqa: ARG001 - the argument is kept
            raise TransientTaskError

        last = get_settings().TASKIQ_RETRY_COUNT
        source = self._run(
            flaky,
            labels={"_retries": last, MESSAGE_ID_LABEL: str(uuid.UUID(int=7))},
            user_id="u-1",
        )

        [run] = self._of(JobRun)
        [letter] = self._of(DeadLetter)
        assert source.added == []
        assert run.status is JobRunStatus.FAILED
        assert run.attempt == last + 1
        assert run.outbox_message_id == uuid.UUID(int=7)
        assert letter.reason is DeadLetterReason.RETRIES_EXHAUSTED
        assert letter.kwargs == {"user_id": "u-1"}
        assert letter.labels == {MESSAGE_ID_LABEL: str(uuid.UUID(int=7))}
        assert letter.attempts == last + 1

    def test_a_bug_is_a_dead_letter_at_once(self) -> None:
        async def broken() -> None:
            raise RuntimeError("bug with a user's email in the message")

        source = self._run(broken)

        [run] = self._of(JobRun)
        [letter] = self._of(DeadLetter)
        assert source.added == []
        assert (run.status, run.error_type) == (JobRunStatus.FAILED, "RuntimeError")
        assert letter.reason is DeadLetterReason.FAILED

    def test_success_keeps_the_summary_and_the_request_id(self) -> None:
        seen: dict[str, object] = {}

        async def counts() -> dict[str, int]:
            seen.update(structlog.contextvars.get_contextvars())
            return {"deleted": 4}

        self._run(counts, labels={REQUEST_ID_LABEL: "req-9"})

        [run] = self._of(JobRun)
        assert run.status is JobRunStatus.SUCCEEDED
        assert run.summary == {"deleted": 4}
        assert run.request_id == "req-9"
        assert seen["request_id"] == "req-9"
        assert "request_id" not in structlog.contextvars.get_contextvars()

    def test_a_paused_task_does_not_run_unless_forced(self) -> None:
        ran: list[bool] = []

        async def paused() -> None:
            ran.append(True)

        set_pauses({"jobs_probe.paused": None})
        try:
            self._run(paused)
            self._run(paused, labels={FORCE_LABEL: True})
        finally:
            set_pauses({})

        statuses = [run.status for run in self._of(JobRun)]
        assert statuses == [JobRunStatus.SKIPPED_PAUSED, JobRunStatus.SUCCEEDED]
        assert ran == [True]
        assert self._of(DeadLetter) == []

    def test_a_crash_loop_ends_in_a_dead_letter_without_a_run(self) -> None:
        ran: list[bool] = []

        async def crashes() -> None:
            ran.append(True)

        self._run(crashes, deliveries=6)

        [run] = self._of(JobRun)
        [letter] = self._of(DeadLetter)
        assert ran == []
        assert (run.status, run.delivery) == (JobRunStatus.DEAD_LETTERED, 6)
        assert letter.reason is DeadLetterReason.DELIVERY_CAP

    def test_a_message_past_its_deadline_is_expired(self) -> None:
        ran: list[bool] = []

        async def late() -> None:
            ran.append(True)

        self._run(late, labels={DEADLINE_LABEL: 1})

        [letter] = self._of(DeadLetter)
        assert ran == []
        assert letter.reason is DeadLetterReason.EXPIRED

    def test_a_failing_record_does_not_change_the_outcome(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def broken_factory(_state: object) -> object:
            raise RuntimeError("database down")

        monkeypatch.setattr(tracking, "task_session_factory", broken_factory)

        async def fine() -> int:
            return 1

        source = self._run(fine)

        assert source.added == []
        assert self.rows == []


def _tasks_module(*tasks: object) -> ModuleType:
    tasks_module = ModuleType(__name__)
    for index, value in enumerate(tasks):
        setattr(tasks_module, f"task_{index}", value)
    return tasks_module


@task(task_name="jobs_registry_probe.slow", timeout=600)
async def slow_task() -> None:
    """A task whose timeout reaches the redelivery idle time; never runs."""


@task(task_name="jobs_registry_probe.ok")
async def ok_task() -> None:
    """A task with the default labels; never runs."""


class TestRegistryChecks:
    def test_the_default_labels_pass(self) -> None:
        module = Module(
            name="jobs_registry_probe",
            router=APIRouter(),
            tasks=_tasks_module(ok_task),
        )

        assert build_registry([module]).task_modules == {
            "jobs_registry_probe.ok": "jobs_registry_probe"
        }

    def test_a_timeout_at_the_redelivery_idle_time_is_refused(self) -> None:
        module = Module(
            name="jobs_registry_probe",
            router=APIRouter(),
            tasks=_tasks_module(slow_task),
        )

        with pytest.raises(RegistryError, match="timeout"):
            build_registry([module])

    def _badge_module(self, badge: str, route: str = "/badge") -> Module:
        admin_router = APIRouter()

        @admin_router.get(route)
        async def badge_route() -> dict[str, int]:
            return {"count": 0}

        return Module(
            name="notes",
            router=APIRouter(),
            permissions=(
                Permission(name="notes:note.read", scope="platform", description="p"),
            ),
            admin=AdminContribution(
                router=admin_router,
                nav=(
                    AdminNavItem(
                        label_key="notes",
                        route="/notes",
                        icon="note",
                        permission="notes:note.read",
                        badge=badge,
                    ),
                ),
            ),
        )

    def test_a_badge_on_a_get_route_of_the_module(self) -> None:
        build_registry([self._badge_module("/admin/notes/badge")])

    @pytest.mark.parametrize(
        "badge",
        ["/admin/other/badge", "admin/notes/badge", "/admin/notes/missing"],
        ids=["other-module", "relative", "no-route"],
    )
    def test_any_other_badge_is_refused(self, badge: str) -> None:
        with pytest.raises(RegistryError, match="badge"):
            build_registry([self._badge_module(badge)])
