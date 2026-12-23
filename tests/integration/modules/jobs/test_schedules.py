"""Scheduled tasks: list, pause, resume, run now, and what the worker does."""

import json
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.core.jobs import is_paused
from tests.helpers import (
    Db,
    app_of,
    assert_problem,
    audit_changes,
    call_in_app,
    insert_job_run,
    relay_dispatches_now,
)
from tests.integration.modules.jobs.conftest import (
    REASON,
    REASON_TEXT,
    Call,
    Staff,
    StaffFactory,
    caller,
)
from tests.jobs_harness import RAN, Worker, tick_task, wait_until

CLEANUP = "users.cleanup"
JOBS_CLEANUP = "maintenance.jobs_cleanup"
TICK = "jobsprobe.tick"
BODY = {"reason": REASON}


@pytest.fixture
def admin(client: TestClient, staff: StaffFactory) -> Staff:
    return staff(client, "root", "admin")


@pytest.fixture
def call(client: TestClient, admin: Staff) -> Call:
    return caller(client, admin)


def _schedule(call: Call, name: str) -> dict[str, Any]:
    [found] = [s for s in call("GET", "/schedules").json() if s["task_name"] == name]
    return found


def _dispatches(db: Db) -> list[dict[str, Any]]:
    return [
        dict(row)
        for row in db.rows(
            "SELECT id, kind, task_name, kwargs, labels, actor_id FROM job_dispatches"
        )
    ]


class TestList:
    def test_the_next_three_runs_follow_the_cron_expression(self, call: Call) -> None:
        before = datetime.now(UTC)

        schedule = _schedule(call, JOBS_CLEANUP)

        runs = [datetime.fromisoformat(str(run)) for run in schedule["next_runs"]]
        assert schedule["cron"] == "53 4 * * *"
        assert schedule["module"] == "core"
        assert len(runs) == 3
        assert all(run > before for run in runs)
        assert all((run.hour, run.minute, run.second) == (4, 53, 0) for run in runs)
        assert [b - a for a, b in pairwise(runs)] == [timedelta(days=1)] * 2

    def test_a_pause_shows_its_category_and_never_the_reason_text(
        self, call: Call, admin: Staff
    ) -> None:
        until = (datetime.now(UTC) + timedelta(hours=2)).isoformat()
        call("POST", f"/schedules/{CLEANUP}/pause", json={"until": until, **BODY})

        pause = _schedule(call, CLEANUP)["pause"]

        assert pause["reason_category"] == "incident"
        assert pause["actor_id"] == admin.id
        assert REASON_TEXT not in json.dumps(pause)

    def test_a_pause_past_its_end_is_not_listed(self, call: Call, db: Db) -> None:
        db.execute(
            "INSERT INTO job_pauses (task_name, reason_category, until) "
            "VALUES (:t, 'maintenance', now() - interval '5 minutes')",
            t=CLEANUP,
        )

        assert _schedule(call, CLEANUP)["pause"] is None

    def test_the_last_run_is_the_newest_run_of_the_task(
        self, call: Call, db: Db
    ) -> None:
        insert_job_run(db, task_name=CLEANUP, started="-2 hours", status="failed")
        newest = insert_job_run(db, task_name=CLEANUP, started="-1 hour")

        assert _schedule(call, CLEANUP)["last_run"]["id"] == newest


class TestPauseAndResume:
    def test_pause_stores_the_end_audits_with_the_reason_and_replaces_an_earlier_pause(
        self, call: Call, db: Db
    ) -> None:
        until = datetime.now(UTC) + timedelta(days=2)

        first = call(
            "POST",
            f"/schedules/{CLEANUP}/pause",
            json={"until": until.isoformat(), **BODY},
        )
        second = call("POST", f"/schedules/{CLEANUP}/pause", json=BODY)

        assert first.status_code == 200, first.text
        assert second.status_code == 200, second.text
        assert second.json()["pause"]["until"] is None
        assert db.scalar("SELECT count(*) FROM job_pauses") == 1
        paused, replaced = audit_changes(db, "jobs.schedule_paused")
        assert paused["details"]["task_name"] == CLEANUP
        assert paused["details"]["until"] is not None
        assert replaced["details"]["until"] is None
        assert paused["details"]["reason_category"] == "incident"
        assert paused["reason"] == REASON_TEXT
        assert REASON_TEXT not in json.dumps(paused["details"])

    def test_resume_ends_the_pause_and_audits_it(self, call: Call, db: Db) -> None:
        call("POST", f"/schedules/{CLEANUP}/pause", json=BODY)

        r = call("POST", f"/schedules/{CLEANUP}/resume", json=BODY)

        assert r.status_code == 200, r.text
        assert r.json()["pause"] is None
        assert db.scalar("SELECT count(*) FROM job_pauses") == 0
        [event] = audit_changes(db, "jobs.schedule_resumed")
        assert event["actor_type"] == "admin"
        assert event["details"]["expired"] is False
        assert event["reason"] == REASON_TEXT

    def test_resuming_a_task_that_is_not_paused_is_a_409(
        self, call: Call, db: Db
    ) -> None:
        r = call("POST", f"/schedules/{CLEANUP}/resume", json=BODY)

        assert_problem(r, 409, "schedule_not_paused")
        assert audit_changes(db, "jobs.schedule_resumed") == []

    @pytest.mark.parametrize("action", ["pause", "resume", "run"])
    @pytest.mark.parametrize("task", ["users.send_token_email", "no.such.task"])
    def test_a_task_without_a_cron_schedule_is_a_404(
        self, call: Call, db: Db, action: str, task: str
    ) -> None:
        r = call("POST", f"/schedules/{task}/{action}", json=BODY)

        assert_problem(r, 404, "schedule_not_found")
        assert r.headers["content-type"].startswith("application/problem+json")
        assert db.scalar("SELECT count(*) FROM job_pauses") == 0
        assert db.scalar("SELECT count(*) FROM job_dispatches") == 0


class TestRunNow:
    def test_it_queues_a_forced_run_for_the_admin_and_audits_it(
        self, call: Call, admin: Staff, db: Db
    ) -> None:
        call("POST", f"/schedules/{CLEANUP}/pause", json=BODY)

        r = call("POST", f"/schedules/{CLEANUP}/run", json=BODY)

        assert r.status_code == 202, r.text
        [dispatch] = _dispatches(db)
        assert str(dispatch["id"]) == r.json()["dispatch_id"]
        assert (dispatch["kind"], dispatch["task_name"], dispatch["kwargs"]) == (
            "run_now",
            CLEANUP,
            {},
        )
        assert dispatch["labels"]["job_force"] == "true"
        assert str(dispatch["actor_id"]) == admin.id
        [event] = audit_changes(db, "jobs.schedule_run_requested")
        assert event["details"]["dispatch_id"] == r.json()["dispatch_id"]
        assert event["details"]["reason_category"] == "incident"
        assert event["reason"] == REASON_TEXT


class TestThroughTheWorker:
    """The API, the relay, the stream and a real worker, in one app."""

    @pytest.fixture
    def admin(self, stack: TestClient, staff: StaffFactory) -> Staff:
        return staff(stack, "root", "admin")

    def test_pause_run_now_and_resume(
        self, stack: TestClient, worker: Worker, admin: Staff, db: Db
    ) -> None:
        call = caller(stack, admin)

        async def tick() -> None:
            await worker.send(tick_task)
            await worker.settle()

        assert call("POST", f"/schedules/{TICK}/pause", json=BODY).status_code == 200
        wait_until(stack, lambda: is_paused(TICK))
        call_in_app(stack, tick)
        paused_runs = db.rows(
            "SELECT status FROM job_runs WHERE task_name = :t", t=TICK
        )
        assert [row["status"] for row in paused_runs] == ["skipped_paused"]
        assert RAN == []

        r = call("POST", f"/schedules/{TICK}/run", json=BODY)
        assert r.status_code == 202, r.text

        async def relay_and_settle() -> int:
            sent = await relay_dispatches_now(app_of(stack))
            await worker.settle()
            return sent

        assert call_in_app(stack, relay_and_settle) == 1
        assert RAN == ["tick"]
        statuses = [
            row["status"]
            for row in db.rows(
                "SELECT status FROM job_runs WHERE task_name = :t "
                "ORDER BY started_at, id",
                t=TICK,
            )
        ]
        assert statuses == ["skipped_paused", "succeeded"]
        last = _last_run(call)
        assert last["status"] == "succeeded"

        assert call("POST", f"/schedules/{TICK}/resume", json=BODY).status_code == 200
        wait_until(stack, lambda: not is_paused(TICK))
        call_in_app(stack, tick)

        assert RAN == ["tick", "tick"]


def _last_run(call: Call) -> dict[str, object]:
    schedule = _schedule(call, TICK)
    last = schedule["last_run"]
    assert isinstance(last, dict)
    return last
