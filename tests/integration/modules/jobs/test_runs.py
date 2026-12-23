"""The run records and the task catalogue with its figures."""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from httpx2 import Response

from tests.helpers import Db, assert_problem, insert_job_run
from tests.integration.modules.jobs.conftest import Call, Staff, StaffFactory, caller

CLEANUP = "users.cleanup"
MAIL = "auth.send_token_email"


@pytest.fixture
def admin(client: TestClient, staff: StaffFactory) -> Staff:
    return staff(client, "root", "admin")


@pytest.fixture
def call(client: TestClient, admin: Staff) -> Call:
    return caller(client, admin)


def _ids(r: Response) -> list[str]:
    return [item["id"] for item in r.json()["items"]]


class TestRuns:
    def test_filters_and_paging_newest_first(self, call: Call, db: Db) -> None:
        oldest = insert_job_run(db, started="-3 hours", status="failed")
        middle = insert_job_run(db, started="-2 hours", task_name=MAIL, module="auth")
        newest = insert_job_run(db, started="-1 hour")

        everything = call("GET", "/runs")
        by_task = call("GET", "/runs", params={"task_name": MAIL})
        by_status = call("GET", "/runs", params={"status": "failed"})
        first = call("GET", "/runs", params={"limit": 2})
        second = call(
            "GET", "/runs", params={"limit": 2, "cursor": first.json()["next_cursor"]}
        )

        assert _ids(everything) == [newest, middle, oldest]
        assert _ids(by_task) == [middle]
        assert _ids(by_status) == [oldest]
        assert _ids(first) == [newest, middle]
        assert _ids(second) == [oldest]
        assert second.json()["next_cursor"] is None

    def test_the_time_range_picks_the_runs_started_inside_it(
        self, call: Call, db: Db
    ) -> None:
        insert_job_run(db, started="-3 hours")
        inside = insert_job_run(db, started="-2 hours")
        insert_job_run(db, started="-1 hour")
        now = datetime.now(UTC)

        r = call(
            "GET",
            "/runs",
            params={
                "from": (now - timedelta(minutes=150)).isoformat(),
                "to": (now - timedelta(minutes=90)).isoformat(),
            },
        )

        assert _ids(r) == [inside]

    def test_a_run_shows_its_counts_and_nothing_of_the_arguments(
        self, call: Call, db: Db
    ) -> None:
        run = insert_job_run(db, summary={"sessions_deleted": 2})

        r = call("GET", f"/runs/{run}")

        assert r.status_code == 200, r.text
        assert r.json()["summary"] == {"sessions_deleted": 2}
        assert set(r.json()) == {
            "id",
            "task_id",
            "task_name",
            "module",
            "status",
            "attempt",
            "delivery",
            "outbox_message_id",
            "request_id",
            "dispatch_id",
            "worker_id",
            "started_at",
            "finished_at",
            "duration_ms",
            "error_type",
            "summary",
        }

    def test_an_unknown_run_or_message_is_a_404_problem(self, call: Call) -> None:
        run = call("GET", f"/runs/{uuid.uuid4()}")
        message = call("GET", "/messages/no-such-task-id")

        assert_problem(run, 404, "job_run_not_found")
        assert_problem(message, 404, "job_message_not_found")
        assert run.headers["content-type"].startswith("application/problem+json")


class TestCatalogue:
    def test_the_figures_count_runs_and_leave_retries_and_skips_out_of_the_rate(
        self, call: Call, db: Db
    ) -> None:
        for _ in range(3):
            insert_job_run(db, task_name=CLEANUP, status="succeeded")
        insert_job_run(db, task_name=CLEANUP, status="failed")
        insert_job_run(db, task_name=CLEANUP, status="retrying")
        insert_job_run(db, task_name=CLEANUP, status="skipped_paused")
        insert_job_run(db, task_name=CLEANUP, status="failed", started="-3 days")

        r = call("GET", "/tasks")

        assert r.status_code == 200, r.text
        task = next(t for t in r.json() if t["task_name"] == CLEANUP)
        day, week = task["stats_24h"], task["stats_7d"]
        assert day["runs"] == 6
        assert day["failure_rate"] == 0.25
        assert (day["p50_ms"], day["p95_ms"]) == (120, 120)
        assert day["last_success_at"] is not None
        assert day["last_failure_at"] is not None
        assert week["runs"] == 7
        assert week["failure_rate"] == 0.4

    def test_a_task_without_runs_has_zero_figures(self, call: Call) -> None:
        task = next(t for t in call("GET", "/tasks").json() if t["task_name"] == MAIL)

        assert task["stats_24h"] == {
            "runs": 0,
            "failure_rate": 0.0,
            "p50_ms": None,
            "p95_ms": None,
            "last_success_at": None,
            "last_failure_at": None,
        }
        assert task["labels"]["retry"] is True
        assert task["labels"]["timeout"] > 0
        assert task["module"] == "auth"
        assert task["topics"]
        assert task["kill_switch_on"] is True
