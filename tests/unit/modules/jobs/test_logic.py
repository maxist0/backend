"""Pure logic of the jobs module: next cron runs, badge tone, figures, schemas."""

from datetime import UTC, datetime, timedelta
from enum import StrEnum
from types import SimpleNamespace
from typing import cast

import pytest
from pydantic import BaseModel, Field, ValidationError

from app.core import AdminJob, ReasonCategory, Registry, utcnow
from app.core.contract.declarations import AnyTask
from app.modules.jobs import crud
from app.modules.jobs.schemas import (
    ADMIN_JOB_MAX_PARAMS,
    PAUSE_MAX_DAYS,
    PauseScheduleRequest,
    StartAdminJobRequest,
)
from app.modules.jobs.service import badge_tone, list_admin_jobs, next_runs
from app.modules.jobs.service._shared import cron_of
from app.modules.jobs.service.catalogue import task_labels, task_stats_response
from app.modules.jobs.service.overview import (
    THROUGHPUT_HOURS,
    failure_rate,
    throughput,
)

NOW = datetime(2026, 12, 22, 10, 17, 42, tzinfo=UTC)
REASON = {"category": "maintenance", "text": "nightly batch"}


class TestNextRuns:
    def test_a_daily_cron_runs_on_the_next_three_days(self) -> None:
        assert next_runs("0 3 * * *", NOW) == [
            datetime(2026, 12, 23, 3, 0, tzinfo=UTC),
            datetime(2026, 12, 24, 3, 0, tzinfo=UTC),
            datetime(2026, 12, 25, 3, 0, tzinfo=UTC),
        ]

    def test_the_current_minute_is_past(self) -> None:
        """The scheduler sent the run of 10:17 at its start."""
        assert next_runs("* * * * *", NOW) == [
            datetime(2026, 12, 22, 10, 18, tzinfo=UTC),
            datetime(2026, 12, 22, 10, 19, tzinfo=UTC),
            datetime(2026, 12, 22, 10, 20, tzinfo=UTC),
        ]

    def test_a_step_expression(self) -> None:
        assert next_runs("*/5 * * * *", NOW, count=2) == [
            datetime(2026, 12, 22, 10, 20, tzinfo=UTC),
            datetime(2026, 12, 22, 10, 25, tzinfo=UTC),
        ]

    def test_a_weekly_cron_is_found_within_the_horizon(self) -> None:
        # 2026-12-22 is a Tuesday; Monday is 1.
        assert next_runs("30 4 * * 1", NOW, count=1) == [
            datetime(2026, 12, 28, 4, 30, tzinfo=UTC)
        ]

    def test_fewer_when_the_expression_matches_rarely(self) -> None:
        """Only one 25 December within 8 days; 1 January is beyond them."""
        assert next_runs("0 0 25 12 *", NOW) == [
            datetime(2026, 12, 25, 0, 0, tzinfo=UTC)
        ]
        assert next_runs("0 0 1 1 *", NOW) == []

    def test_an_expression_pycron_rejects_gives_none(self) -> None:
        assert next_runs("not a cron", NOW) == []


class TestCronOf:
    @pytest.mark.parametrize(
        ("labels", "expected"),
        [
            ({"schedule": [{"cron": "0 3 * * *"}]}, "0 3 * * *"),
            ({"schedule": [{"time": "x"}, {"cron": "1 2 * * *"}]}, "1 2 * * *"),
            ({"schedule": []}, None),
            ({"schedule": "0 3 * * *"}, None),
            ({}, None),
        ],
    )
    def test_the_first_cron_entry(
        self, labels: dict[str, object], expected: str | None
    ) -> None:
        assert cron_of(labels) == expected


class TestBadgeTone:
    def test_no_open_dead_letter_is_neutral(self) -> None:
        assert badge_tone(0) == "neutral"

    @pytest.mark.parametrize("count", [1, 7, 1000])
    def test_any_open_dead_letter_is_destructive(self, count: int) -> None:
        assert badge_tone(count) == "destructive"


class TestThroughput:
    def test_every_hour_of_the_last_day_oldest_first_with_zeros(self) -> None:
        current = NOW.replace(minute=0, second=0, microsecond=0)
        counts = [
            crud.HourCounts(current, 5, 1),
            crud.HourCounts(current - timedelta(hours=3), 2, 0),
        ]

        buckets = throughput(counts, NOW)

        assert len(buckets) == THROUGHPUT_HOURS
        assert buckets[0].hour == current - timedelta(hours=THROUGHPUT_HOURS - 1)
        assert buckets[-1].hour == current
        assert (buckets[-1].succeeded, buckets[-1].failed) == (5, 1)
        assert (buckets[-4].succeeded, buckets[-4].failed) == (2, 0)
        assert sum(bucket.succeeded for bucket in buckets) == 7

    def test_an_hour_in_another_offset_is_the_same_hour(self) -> None:
        current = NOW.replace(minute=0, second=0, microsecond=0)
        berlin = current.astimezone(
            datetime.fromisoformat("2026-12-22T00:00:00+01:00").tzinfo
        )

        assert throughput([crud.HourCounts(berlin, 3, 0)], NOW)[-1].succeeded == 3

    def test_the_failure_rate_is_failed_among_finished(self) -> None:
        buckets = throughput(
            [crud.HourCounts(NOW.replace(minute=0, second=0, microsecond=0), 3, 1)],
            NOW,
        )

        assert failure_rate(buckets) == 0.25

    def test_no_runs_is_a_rate_of_zero(self) -> None:
        assert failure_rate(throughput([], NOW)) == 0.0


class TestTaskFigures:
    def test_labels(self) -> None:
        labels = task_labels(
            {
                "retry_on_error": True,
                "timeout": 300,
                "max_age_seconds": "86400",
                "schedule": [{"cron": "0 3 * * *"}],
            }
        )

        assert labels.model_dump() == {
            "retry": True,
            "timeout": 300.0,
            "max_age": 86400.0,
            "cron": "0 3 * * *",
        }

    def test_missing_labels(self) -> None:
        assert task_labels({}).model_dump() == {
            "retry": False,
            "timeout": None,
            "max_age": None,
            "cron": None,
        }

    def test_stats_of_a_task_without_runs(self) -> None:
        stats = task_stats_response(None)

        assert (stats.runs, stats.failure_rate, stats.p50_ms) == (0, 0.0, None)

    def test_stats_round_the_percentiles_and_leave_retries_out_of_the_rate(
        self,
    ) -> None:
        stats = task_stats_response(
            crud.TaskStatsRow(
                task_name="users.cleanup",
                runs=10,
                succeeded=6,
                failed=2,
                p50_ms=120.4,
                p95_ms=980.6,
                last_success_at=NOW,
                last_failure_at=None,
            )
        )

        assert stats.runs == 10
        assert stats.failure_rate == 0.25
        assert (stats.p50_ms, stats.p95_ms) == (120, 981)


class Scope(StrEnum):
    ALL = "all"
    STALE = "stale"


class RebuildParams(BaseModel):
    since: str = Field(max_length=10, description="ISO date")
    scope: Scope = Scope.STALE
    limit: int = Field(default=100, ge=1, le=1000)


def test_admin_jobs_export_their_params_schema() -> None:
    job = AdminJob(
        task=cast("AnyTask", SimpleNamespace(task_name="notes.rebuild")),
        params=RebuildParams,
        permission="notes:index.rebuild",
        label_key="admin.notes.rebuild",
    )
    registry = cast(
        "Registry",
        SimpleNamespace(
            modules=(
                SimpleNamespace(name="users", admin=None),
                SimpleNamespace(name="notes", admin=SimpleNamespace(jobs=(job,))),
            )
        ),
    )

    [answer] = list_admin_jobs(registry)

    assert (answer.name, answer.module, answer.label_key, answer.permission) == (
        "notes.rebuild",
        "notes",
        "admin.notes.rebuild",
        "notes:index.rebuild",
    )
    assert answer.params_schema == RebuildParams.model_json_schema()
    assert answer.params_schema["required"] == ["since"]


class TestRequests:
    def test_a_pause_until_in_the_future(self) -> None:
        until = utcnow() + timedelta(hours=2)

        body = PauseScheduleRequest.model_validate({"until": until, "reason": REASON})

        assert body.until == until
        assert body.reason.category is ReasonCategory.MAINTENANCE

    def test_a_pause_without_end(self) -> None:
        assert PauseScheduleRequest.model_validate({"reason": REASON}).until is None

    @pytest.mark.parametrize(
        "until",
        [
            timedelta(minutes=-1),
            timedelta(days=PAUSE_MAX_DAYS + 1),
        ],
    )
    def test_a_pause_end_out_of_range_is_refused(self, until: timedelta) -> None:
        with pytest.raises(ValidationError):
            PauseScheduleRequest.model_validate(
                {"until": utcnow() + until, "reason": REASON}
            )

    def test_a_naive_pause_end_is_refused(self) -> None:
        with pytest.raises(ValidationError):
            PauseScheduleRequest.model_validate(
                {"until": "2099-01-01T00:00:00", "reason": REASON}
            )

    def test_unknown_fields_are_refused(self) -> None:
        with pytest.raises(ValidationError):
            StartAdminJobRequest.model_validate(
                {"params": {}, "reason": REASON, "x": 1}
            )

    def test_the_parameter_count_is_bounded(self) -> None:
        params = {f"p{i}": i for i in range(ADMIN_JOB_MAX_PARAMS + 1)}

        with pytest.raises(ValidationError):
            StartAdminJobRequest.model_validate({"params": params, "reason": REASON})
