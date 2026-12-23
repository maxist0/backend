"""The jobs admin routes against PostgreSQL and Redis: one pass per route.

A first suite written with the module; the risk-based suite extends it.
"""

import json
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import pytest
import redis.asyncio as redis
from fastapi.testclient import TestClient
from httpx2 import Response

from app.core.jobs import get_state_redis
from app.modules.jobs.tasks import end_expired_pauses_task
from tests.helpers import (
    Db,
    app_of,
    bearer,
    call_in_app,
    forge_admin_access_token,
    insert_platform_role,
    register_ok,
    relay_dispatches_now,
    run_task,
    user_id_of,
)
from tests.jobs_harness import RAN, Worker

JOBS = "/api/v1/admin/jobs"
REASON = {"category": "incident", "text": "ticket 4711"}
CLEANUP = "users.cleanup"
MAIL_TASK = "users.send_token_email"
TICK = "jobsprobe.tick"


@dataclass(frozen=True)
class Person:
    id: str
    token: str


type Call = Callable[..., Response]


@pytest.fixture
def person(client: TestClient, db: Db) -> Callable[[str, str], Person]:
    def make(username: str, role: str) -> Person:
        register_ok(client, username=username)
        user_id = user_id_of(db, username)
        insert_platform_role(db, user_id, role)
        return Person(user_id, forge_admin_access_token(user_id))

    return make


def _caller(client: TestClient, who: Person) -> Call:
    def send(method: str, path: str, **kwargs: Any) -> Response:  # noqa: ANN401 - passed on to httpx
        return client.request(
            method, f"{JOBS}{path}", headers=bearer(who.token), **kwargs
        )

    return send


@pytest.fixture
def admin(person: Callable[[str, str], Person]) -> Person:
    return person("root", "admin")


@pytest.fixture
def call(client: TestClient, admin: Person) -> Call:
    return _caller(client, admin)


def _insert_run(db: Db, *, task_id: str, status: str, attempt: int = 1) -> str:
    run_id = str(uuid.uuid7())
    db.execute(
        "INSERT INTO job_runs (id, task_id, task_name, module, status, attempt, "
        "delivery, worker_id, started_at, finished_at, duration_ms, summary) "
        "VALUES (:id, :task_id, :task_name, 'users', :status, :attempt, 1, 'w1', "
        "now() - interval '1 minute', now(), 120, CAST(:summary AS jsonb))",
        id=run_id,
        task_id=task_id,
        task_name=CLEANUP,
        status=status,
        attempt=attempt,
        summary=json.dumps({"sessions_deleted": 2}),
    )
    return run_id


def _insert_dead_letter(db: Db, *, task_name: str = MAIL_TASK) -> str:
    letter_id = str(uuid.uuid7())
    db.execute(
        "INSERT INTO dead_letters (id, task_id, task_name, kwargs, labels, reason, "
        "error_type, attempts, status) VALUES (:id, :task_id, :task_name, "
        "CAST(:kwargs AS jsonb), CAST(:labels AS jsonb), 'retries_exhausted', "
        "'TransientTaskError', 4, 'open')",
        id=letter_id,
        task_id=uuid.uuid4().hex,
        task_name=task_name,
        kwargs=json.dumps({"token_id": str(uuid.uuid4())}),
        labels=json.dumps({"request_id": "req-1", "job_deadline": "1"}),
    )
    return letter_id


def _events(db: Db, event_type: str) -> list[dict[str, Any]]:
    return [
        dict(row)
        for row in db.rows(
            "SELECT e.actor_type, e.details, p.reason FROM audit_events e "
            "LEFT JOIN audit_event_pii p ON p.event_id = e.id "
            "WHERE e.event_type = :t ORDER BY e.id",
            t=event_type,
        )
    ]


class TestReads:
    def test_the_overview(self, call: Call, db: Db) -> None:
        _insert_run(db, task_id="a" * 32, status="succeeded")
        _insert_run(db, task_id="b" * 32, status="failed")
        _insert_dead_letter(db)

        r = call("GET", "/overview")

        assert r.status_code == 200, r.text
        body = r.json()
        assert set(body) == {
            "queue",
            "outbox",
            "dead_letters_open",
            "failure_rate_24h",
            "throughput",
            "workers",
            "scheduler",
            "state_available",
        }
        assert body["state_available"] is True
        assert body["dead_letters_open"] == 1
        assert body["failure_rate_24h"] == 0.5
        assert len(body["throughput"]) == 24
        assert sum(bucket["succeeded"] for bucket in body["throughput"]) == 1
        assert body["scheduler"]["warning"] is False

    def test_the_overview_without_the_broker_redis(
        self, client: TestClient, call: Call, db: Db
    ) -> None:
        class DownRedis:
            async def xlen(self, _name: str) -> int:
                raise redis.ConnectionError("refused")

        _insert_run(db, task_id="d" * 32, status="succeeded")
        _insert_dead_letter(db)
        overrides = app_of(client).dependency_overrides
        overrides[get_state_redis] = DownRedis
        try:
            r = call("GET", "/overview")
        finally:
            overrides.pop(get_state_redis)

        assert r.status_code == 200, r.text
        body = r.json()
        assert body["state_available"] is False
        assert (body["queue"], body["workers"], body["scheduler"]) == (None, None, None)
        assert body["dead_letters_open"] == 1
        assert body["outbox"] == {"unpublished": 0, "oldest_age_seconds": 0.0}
        assert sum(bucket["succeeded"] for bucket in body["throughput"]) == 1

    def test_runs_messages_and_one_run(self, call: Call, db: Db) -> None:
        task_id = "c" * 32
        first = _insert_run(db, task_id=task_id, status="retrying")
        _insert_run(db, task_id=task_id, status="succeeded", attempt=2)

        page = call("GET", "/runs", params={"status": "retrying", "task_name": CLEANUP})
        one = call("GET", f"/runs/{first}")
        message = call("GET", f"/messages/{task_id}")

        assert page.status_code == 200, page.text
        assert [item["id"] for item in page.json()["items"]] == [first]
        assert one.json()["summary"] == {"sessions_deleted": 2}
        assert [run["attempt"] for run in message.json()["runs"]] == [1, 2]
        assert message.json()["dead_letter"] is None
        assert call("GET", f"/runs/{uuid.uuid4()}").status_code == 404
        assert call("GET", "/messages/nothing").status_code == 404

    def test_an_empty_time_range_is_a_422(self, call: Call) -> None:
        r = call(
            "GET",
            "/runs",
            params={"from": "2026-12-22T10:00:00Z", "to": "2026-12-22T09:00:00Z"},
        )

        assert r.status_code == 422

    def test_dead_letters_and_the_badge(self, call: Call, db: Db) -> None:
        letter = _insert_dead_letter(db)

        page = call("GET", "/dead-letters", params={"status": "open"})
        one = call("GET", f"/dead-letters/{letter}")
        badge = call("GET", "/dead-letters/badge")

        assert page.status_code == 200, page.text
        assert [item["id"] for item in page.json()["items"]] == [letter]
        assert one.json()["module"] == "users"
        assert "token_id" in one.json()["kwargs"]
        assert badge.json() == {"count": 1, "tone": "destructive"}

    def test_schedules_tasks_and_admin_jobs(self, call: Call) -> None:
        schedules = call("GET", "/schedules")
        tasks = call("GET", "/tasks")
        jobs = call("GET", "/admin-jobs")

        assert schedules.status_code == 200, schedules.text
        cleanup = next(s for s in schedules.json() if s["task_name"] == CLEANUP)
        assert cleanup["module"] == "users"
        assert len(cleanup["next_runs"]) == 3
        assert cleanup["pause"] is None
        assert cleanup["pausable"] is True
        own = next(
            s for s in schedules.json() if s["task_name"] == "jobs.end_expired_pauses"
        )
        assert own["pausable"] is False
        assert tasks.status_code == 200, tasks.text
        mail = next(t for t in tasks.json() if t["task_name"] == MAIL_TASK)
        assert mail["labels"]["retry"] is True
        assert mail["topics"]
        assert mail["kill_switch_on"] is True
        assert jobs.json() == []

    def test_support_reads_but_cannot_change(
        self, client: TestClient, person: Callable[[str, str], Person], db: Db
    ) -> None:
        support = _caller(client, person("agent", "support"))
        letter = _insert_dead_letter(db)

        assert support("GET", "/overview").status_code == 200
        r = support("POST", f"/dead-letters/{letter}/discard", json={"reason": REASON})

        assert r.status_code == 403
        assert r.json()["code"] == "permission_denied"


class TestDeadLetterChanges:
    def test_a_replay_dispatches_audits_and_closes(self, call: Call, db: Db) -> None:
        letter = _insert_dead_letter(db)

        r = call("POST", f"/dead-letters/{letter}/replay", json={"reason": REASON})

        assert r.status_code == 200, r.text
        assert r.json()["status"] == "replayed"
        dispatch = db.one(
            "SELECT kind, task_name, labels, dead_letter_id FROM job_dispatches"
        )
        assert (dispatch["kind"], dispatch["task_name"]) == ("replay", MAIL_TASK)
        assert str(dispatch["dead_letter_id"]) == letter
        assert dispatch["labels"]["request_id"] == "req-1"
        assert "job_deadline" not in dispatch["labels"]
        [event] = _events(db, "jobs.dead_letter_replayed")
        assert event["details"]["dead_letter_id"] == letter
        assert event["details"]["reason_category"] == "incident"
        assert event["reason"] == "ticket 4711"
        again = call("POST", f"/dead-letters/{letter}/replay", json={"reason": REASON})
        assert again.status_code == 409
        assert again.json()["code"] == "dead_letter_not_open"

    def test_a_discard(self, call: Call, db: Db) -> None:
        letter = _insert_dead_letter(db)

        r = call("POST", f"/dead-letters/{letter}/discard", json={"reason": REASON})

        assert r.status_code == 200, r.text
        assert r.json()["status"] == "discarded"
        assert len(_events(db, "jobs.dead_letter_discarded")) == 1

    def test_a_bulk_replay(self, call: Call, db: Db) -> None:
        for _ in range(3):
            _insert_dead_letter(db)
        _insert_dead_letter(db, task_name="users.send_mfa_enabled_notice")

        r = call(
            "POST",
            "/dead-letters/replay",
            json={"task_name": MAIL_TASK, "reason": REASON},
        )

        assert r.status_code == 200, r.text
        assert r.json() == {"replayed": 3}
        assert db.scalar("SELECT count(*) FROM job_dispatches") == 3
        unknown = call(
            "POST", "/dead-letters/replay", json={"task_name": "x.y", "reason": REASON}
        )
        assert unknown.status_code == 404


class TestScheduleChanges:
    def test_pause_and_resume(self, call: Call, db: Db) -> None:
        paused = call("POST", f"/schedules/{CLEANUP}/pause", json={"reason": REASON})

        assert paused.status_code == 200, paused.text
        assert paused.json()["pause"]["reason_category"] == "incident"
        resumed = call("POST", f"/schedules/{CLEANUP}/resume", json={"reason": REASON})
        assert resumed.status_code == 200, resumed.text
        assert resumed.json()["pause"] is None
        again = call("POST", f"/schedules/{CLEANUP}/resume", json={"reason": REASON})
        assert again.json()["code"] == "schedule_not_paused"
        assert len(_events(db, "jobs.schedule_paused")) == 1
        assert _events(db, "jobs.schedule_resumed")[0]["details"]["expired"] is False

    def test_the_pause_ending_task_cannot_be_paused(self, call: Call, db: Db) -> None:
        r = call(
            "POST", "/schedules/jobs.end_expired_pauses/pause", json={"reason": REASON}
        )

        assert r.status_code == 409
        assert r.json()["code"] == "schedule_not_pausable"
        assert db.scalar("SELECT count(*) FROM job_pauses") == 0
        assert _events(db, "jobs.schedule_paused") == []

    def test_a_task_without_cron_has_no_schedule(self, call: Call) -> None:
        r = call("POST", f"/schedules/{MAIL_TASK}/pause", json={"reason": REASON})

        assert r.status_code == 404
        assert r.json()["code"] == "schedule_not_found"

    def test_run_now_dispatches_with_the_force_label(self, call: Call, db: Db) -> None:
        r = call("POST", f"/schedules/{CLEANUP}/run", json={"reason": REASON})

        assert r.status_code == 202, r.text
        row = db.one("SELECT id, kind, labels FROM job_dispatches")
        assert str(row["id"]) == r.json()["dispatch_id"]
        assert row["kind"] == "run_now"
        assert row["labels"]["job_force"] == "true"
        assert len(_events(db, "jobs.schedule_run_requested")) == 1

    def test_an_expired_pause_is_ended_by_the_system(
        self, client: TestClient, db: Db
    ) -> None:
        db.execute(
            "INSERT INTO job_pauses (task_name, reason_category, until) "
            "VALUES (:t, 'maintenance', now() - interval '1 minute')",
            t=CLEANUP,
        )

        run_task(client, end_expired_pauses_task)

        assert db.scalar("SELECT count(*) FROM job_pauses") == 0
        [event] = _events(db, "jobs.schedule_resumed")
        assert event["actor_type"] == "system"
        assert event["details"]["expired"] is True


def test_an_unknown_admin_job_is_a_404(call: Call) -> None:
    r = call("POST", "/admin-jobs/x.y/runs", json={"params": {}, "reason": REASON})

    assert r.status_code == 404
    assert r.json()["code"] == "admin_job_not_found"


class TestDispatches:
    def test_a_dispatch_and_its_runs(
        self,
        client: TestClient,
        call: Call,
        db: Db,
        person: Callable[[str, str], Person],
    ) -> None:
        r = call("POST", f"/schedules/{CLEANUP}/run", json={"reason": REASON})
        dispatch_id = r.json()["dispatch_id"]
        run_id = _insert_run(db, task_id="e" * 32, status="succeeded")
        db.execute(
            "UPDATE job_runs SET dispatch_id = :d WHERE id = :r",
            d=dispatch_id,
            r=run_id,
        )

        one = call("GET", f"/dispatches/{dispatch_id}")
        support = _caller(client, person("agent", "support"))

        assert one.status_code == 200, one.text
        body = one.json()
        assert set(body) == {
            "id",
            "kind",
            "task_name",
            "dead_letter_id",
            "created_at",
            "dispatched_at",
            "runs",
        }
        assert (body["kind"], body["task_name"]) == ("run_now", CLEANUP)
        assert [run["id"] for run in body["runs"]] == [run_id]
        assert body["runs"][0]["dispatch_id"] == dispatch_id
        assert support("GET", f"/dispatches/{dispatch_id}").status_code == 200
        missing = call("GET", f"/dispatches/{uuid.uuid4()}")
        assert missing.status_code == 404
        assert missing.json()["code"] == "dispatch_not_found"

    def test_a_replay_event_names_its_dispatch(self, call: Call, db: Db) -> None:
        letter = _insert_dead_letter(db)

        call("POST", f"/dead-letters/{letter}/replay", json={"reason": REASON})

        [event] = _events(db, "jobs.dead_letter_replayed")
        dispatch_id = db.scalar("SELECT id FROM job_dispatches")
        assert event["details"]["dispatch_id"] == str(dispatch_id)
        assert event["details"]["task_name"] == MAIL_TASK

    def test_the_audit_search_links_the_task_and_the_dispatch(
        self, client: TestClient, call: Call, admin: Person
    ) -> None:
        r = call("POST", f"/schedules/{CLEANUP}/run", json={"reason": REASON})
        dispatch_id = r.json()["dispatch_id"]

        search = client.get(
            "/api/v1/admin/audit/events",
            params={"event_type": "jobs.schedule_run_requested"},
            headers=bearer(admin.token),
        )

        assert search.status_code == 200, search.text
        [item] = search.json()["items"]
        refs = {ref["key"]: ref for ref in item["refs"] if ref["role"] == "detail"}
        assert (refs["task_name"]["kind"], refs["task_name"]["id"]) == (
            "jobs.task",
            CLEANUP,
        )
        assert refs["task_name"]["label"] == CLEANUP
        assert refs["task_name"]["description"] == "users"
        assert refs["dispatch_id"]["kind"] == "jobs.dispatch"
        assert refs["dispatch_id"]["id"] == dispatch_id
        assert refs["dispatch_id"]["label"] == f"run_now {CLEANUP}"
        assert refs["dispatch_id"]["description"] == "pending"


class TestRunNowThroughTheWorker:
    @pytest.fixture
    def admin(self, stack: TestClient, db: Db) -> Person:
        register_ok(stack, username="root")
        user_id = user_id_of(db, "root")
        insert_platform_role(db, user_id, "admin")
        return Person(user_id, forge_admin_access_token(user_id))

    def test_the_run_carries_the_dispatch_id(
        self, stack: TestClient, worker: Worker, admin: Person, db: Db
    ) -> None:
        call = _caller(stack, admin)
        r = call("POST", f"/schedules/{TICK}/run", json={"reason": REASON})
        assert r.status_code == 202, r.text
        dispatch_id = r.json()["dispatch_id"]

        async def relay_and_settle() -> int:
            sent = await relay_dispatches_now(app_of(stack))
            await worker.settle()
            return sent

        assert call_in_app(stack, relay_and_settle) == 1
        assert RAN == ["tick"]
        stored = db.scalar(
            "SELECT dispatch_id FROM job_runs WHERE task_name = :t", t=TICK
        )
        assert str(stored) == dispatch_id
        runs = call("GET", f"/dispatches/{dispatch_id}").json()["runs"]
        assert [run["status"] for run in runs] == ["succeeded"]
        assert runs[0]["dispatch_id"] == dispatch_id
