"""The retry schedule source on real Redis: overdue resends and expiring keys.

Known issues 22 and 24 of the backend README: a retry whose send failed was
never offered again, and retry keys never expired.
"""

import datetime as dt
import time
from types import SimpleNamespace

import pytest
from taskiq import ScheduledTask

from app.core.config import get_settings
from app.core.tasks import (
    DEADLINE_LABEL,
    RETRY_SCHEDULE_GRACE_SECONDS,
    RETRY_SCHEDULE_PREFIX,
    OverdueListScheduleSource,
    build_retry_source,
)
from tests.helpers import redis_from_env, run_async


def _schedule(
    when: dt.datetime, *, deadline_in: int | None = None, task_id: str = "t-1"
) -> ScheduledTask:
    labels: dict[str, object] = {}
    if deadline_in is not None:
        labels[DEADLINE_LABEL] = int(time.time()) + deadline_in
    return ScheduledTask(
        task_name="jobsprobe.record",
        labels=labels,
        args=[],
        kwargs={"label": "retry"},
        task_id=task_id,
        time=when,
    )


def _ttl(key: str) -> int:
    with redis_from_env("TASKIQ_BROKER_URL") as r:
        return int(r.ttl(key))


def _source() -> OverdueListScheduleSource:
    return build_retry_source(get_settings())


class TestOverdueRetries:
    def test_a_retry_whose_send_failed_is_offered_again_under_a_new_id(self) -> None:
        """Taskiq's loop never sends an id twice, so the id must change."""
        overdue = dt.datetime.now(dt.UTC) - dt.timedelta(minutes=10)

        async def scenario() -> tuple[list[ScheduledTask], list[ScheduledTask]]:
            source = _source()
            try:
                await source.add_schedule(_schedule(overdue))
                first = await source.get_schedules()
                # The send failed: the loop did not call `post_send`.
                second = await source.get_schedules()
                return first, second
            finally:
                await source.shutdown()

        first, second = run_async(scenario())

        assert [(s.task_id, s.kwargs) for s in first] == [("t-1", {"label": "retry"})]
        assert [(s.task_id, s.kwargs) for s in second] == [("t-1", {"label": "retry"})]
        assert first[0].schedule_id != second[0].schedule_id

    def test_a_renewal_fixes_a_missing_deadline_so_the_expiry_stops_moving(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        overdue = dt.datetime.now(dt.UTC) - dt.timedelta(minutes=10)
        scheduled = ScheduledTask(
            task_name="jobsprobe.record",
            labels={"max_age_seconds": 600},
            args=[],
            kwargs={},
            time=overdue,
        )
        shift = 300.0
        real_time = time.time

        async def scenario() -> tuple[ScheduledTask, int, ScheduledTask, int]:
            source = _source()
            try:
                await source.add_schedule(scheduled)
                [first] = await source.get_schedules()
                first_ttl = _ttl(f"{RETRY_SCHEDULE_PREFIX}:data:{first.schedule_id}")
                # Five minutes later by the scheduler's clock (Redis keeps its own).
                monkeypatch.setattr(
                    "app.core.tasks.time",
                    SimpleNamespace(
                        time=lambda: real_time() + shift, monotonic=time.monotonic
                    ),
                )
                [second] = await source.get_schedules()
                second_ttl = _ttl(f"{RETRY_SCHEDULE_PREFIX}:data:{second.schedule_id}")
                return first, first_ttl, second, second_ttl
            finally:
                await source.shutdown()

        first, first_ttl, second, second_ttl = run_async(scenario())

        assert DEADLINE_LABEL in first.labels
        assert second.labels[DEADLINE_LABEL] == first.labels[DEADLINE_LABEL]
        assert first_ttl <= 600 + RETRY_SCHEDULE_GRACE_SECONDS
        assert second_ttl <= first_ttl - shift + 5

    def test_a_sent_retry_is_not_offered_again(self) -> None:
        overdue = dt.datetime.now(dt.UTC) - dt.timedelta(minutes=10)

        async def scenario() -> list[ScheduledTask]:
            source = _source()
            try:
                await source.add_schedule(_schedule(overdue))
                [offered] = await source.get_schedules()
                await source.post_send(offered)
                return await source.get_schedules()
            finally:
                await source.shutdown()

        assert run_async(scenario()) == []

    def test_a_retry_that_is_not_due_yet_keeps_its_id(self) -> None:
        later = dt.datetime.now(dt.UTC) + dt.timedelta(hours=1)

        async def scenario() -> tuple[str, int]:
            source = _source()
            try:
                scheduled = _schedule(later)
                await source.add_schedule(scheduled)
                offered = await source.get_schedules()
                return scheduled.schedule_id, len(offered)
            finally:
                await source.shutdown()

        schedule_id, offered = run_async(scenario())

        assert offered == 0
        with redis_from_env("TASKIQ_BROKER_URL") as r:
            assert r.exists(f"{RETRY_SCHEDULE_PREFIX}:data:{schedule_id}") == 1


class TestExpiry:
    def test_a_retry_lives_until_its_deadline_plus_the_grace(self) -> None:
        later = dt.datetime.now(dt.UTC) + dt.timedelta(hours=1)
        scheduled = _schedule(later, deadline_in=600)

        async def add() -> None:
            source = _source()
            try:
                await source.add_schedule(scheduled)
            finally:
                await source.shutdown()

        run_async(add())

        expected = 600 + RETRY_SCHEDULE_GRACE_SECONDS
        ttl = _ttl(f"{RETRY_SCHEDULE_PREFIX}:data:{scheduled.schedule_id}")
        assert expected - 30 <= ttl <= expected
        time_key = f"{RETRY_SCHEDULE_PREFIX}:time:{later:%Y-%m-%dT%H:%M}"
        assert expected - 30 <= _ttl(time_key) <= expected

    def test_a_later_retry_lengthens_the_time_key_and_an_earlier_never_shortens(
        self,
    ) -> None:
        later = dt.datetime.now(dt.UTC) + dt.timedelta(hours=1)
        time_key = f"{RETRY_SCHEDULE_PREFIX}:time:{later:%Y-%m-%dT%H:%M}"

        async def add(*deadlines: int) -> None:
            source = _source()
            try:
                for index, deadline in enumerate(deadlines):
                    await source.add_schedule(
                        _schedule(later, deadline_in=deadline, task_id=f"t-{index}")
                    )
            finally:
                await source.shutdown()

        run_async(add(100, 50_000))
        lengthened = _ttl(time_key)
        run_async(add(10))
        kept = _ttl(time_key)

        assert lengthened > 50_000
        assert kept >= lengthened - 30

    def test_a_retry_without_a_deadline_counts_its_max_age(self) -> None:
        later = dt.datetime.now(dt.UTC) + dt.timedelta(hours=1)
        scheduled = ScheduledTask(
            task_name="probe",
            labels={"max_age_seconds": 120},
            args=[],
            kwargs={},
            time=later,
        )

        async def add() -> None:
            source = _source()
            try:
                await source.add_schedule(scheduled)
            finally:
                await source.shutdown()

        run_async(add())

        ttl = _ttl(f"{RETRY_SCHEDULE_PREFIX}:data:{scheduled.schedule_id}")
        assert ttl >= 120 + RETRY_SCHEDULE_GRACE_SECONDS - 30
        assert ttl <= 120 + RETRY_SCHEDULE_GRACE_SECONDS
