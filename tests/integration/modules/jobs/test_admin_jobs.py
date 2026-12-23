"""Manual starts of the jobs that modules declare (`AdminContribution.jobs`).

The probe module `jobsprobe` declares two: `jobsprobe.rebuild`, which
`admin` may start, and `jobsprobe.other`, whose permission only `support`
holds. See `tests/jobs_harness.py`.
"""

import json
from typing import Any

import pytest
from fastapi.testclient import TestClient

from tests.helpers import (
    Db,
    app_of,
    assert_problem,
    audit_changes,
    call_in_app,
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
from tests.jobs_harness import RAN, Worker

REBUILD = "jobsprobe.rebuild"
OTHER = "jobsprobe.other"
PARAMS = {"since": "2026-01-01", "limit": 50}


@pytest.fixture
def admin(stack: TestClient, staff: StaffFactory) -> Staff:
    return staff(stack, "root", "admin")


@pytest.fixture
def call(stack: TestClient, admin: Staff) -> Call:
    return caller(stack, admin)


def _start(call: Call, name: str, params: object, **extra: Any) -> Any:  # noqa: ANN401 - an httpx response
    return call(
        "POST",
        f"/admin-jobs/{name}/runs",
        json={"params": params, "reason": REASON, **extra},
    )


def _nothing_written(db: Db) -> None:
    assert db.scalar("SELECT count(*) FROM job_dispatches") == 0
    assert (
        db.scalar(
            "SELECT count(*) FROM audit_events WHERE event_type = 'jobs.job_started'"
        )
        == 0
    )


class TestCatalogue:
    def test_every_declared_job_is_listed_with_its_parameter_schema(
        self, call: Call
    ) -> None:
        r = call("GET", "/admin-jobs")

        assert r.status_code == 200, r.text
        jobs = {job["name"]: job for job in r.json()}
        assert set(jobs) == {REBUILD, OTHER}
        rebuild = jobs[REBUILD]
        assert rebuild["module"] == "jobsprobe"
        assert rebuild["permission"] == "jobsprobe:report.run"
        assert rebuild["label_key"] == "admin.jobsprobe.rebuild"
        assert rebuild["params_schema"]["required"] == ["since"]
        assert rebuild["params_schema"]["properties"]["limit"]["maximum"] == 1000

    def test_support_sees_the_catalogue(
        self, stack: TestClient, staff: StaffFactory
    ) -> None:
        helper = staff(stack, "helper", "support")

        assert caller(stack, helper)("GET", "/admin-jobs").status_code == 200


class TestStart:
    def test_it_queues_a_manual_dispatch_with_the_validated_parameters(
        self, call: Call, admin: Staff, db: Db
    ) -> None:
        r = _start(call, REBUILD, {"since": "2026-01-01"})

        assert r.status_code == 202, r.text
        row = db.one(
            "SELECT id, kind, task_name, kwargs, labels, actor_id, dispatched_at "
            "FROM job_dispatches"
        )
        assert str(row["id"]) == r.json()["dispatch_id"]
        assert (row["kind"], row["task_name"]) == ("manual", REBUILD)
        # The model's default is filled in; a manual start is not forced past a pause.
        assert row["kwargs"] == {"since": "2026-01-01", "limit": 100}
        assert "job_force" not in row["labels"]
        assert str(row["actor_id"]) == admin.id
        assert row["dispatched_at"] is None

    def test_parameters_the_model_does_not_declare_are_not_dispatched(
        self, call: Call, db: Db
    ) -> None:
        r = _start(call, REBUILD, {**PARAMS, "actor_id": "x", "admin": True})

        assert r.status_code == 202, r.text
        assert db.one("SELECT kwargs FROM job_dispatches")["kwargs"] == PARAMS

    def test_the_audit_event_has_the_reason_but_not_the_parameters(
        self, call: Call, db: Db
    ) -> None:
        r = _start(call, REBUILD, {"since": "2031-05-17", "limit": 777})

        [event] = audit_changes(db, "jobs.job_started")
        assert event["actor_type"] == "admin"
        assert event["details"]["task_name"] == REBUILD
        assert event["details"]["dispatch_id"] == r.json()["dispatch_id"]
        assert event["details"]["reason_category"] == "incident"
        assert event["reason"] == REASON_TEXT
        stored = json.dumps(event["details"]) + str(
            db.rows("SELECT * FROM audit_events")
        )
        assert "2031-05-17" not in stored
        assert "777" not in json.dumps(event["details"])


class TestRefusals:
    @pytest.mark.parametrize(
        ("params", "field"),
        [
            ({}, "params.since"),
            ({"since": "x" * 11}, "params.since"),
            ({"since": 5}, "params.since"),
            ({"since": "2026-01-01", "limit": 0}, "params.limit"),
            ({"since": "2026-01-01", "limit": 1001}, "params.limit"),
            ({"since": "2026-01-01", "limit": "many"}, "params.limit"),
        ],
        ids=["missing", "long", "type", "zero", "huge", "word"],
    )
    def test_parameters_the_model_refuses_are_a_422_at_their_field(
        self, call: Call, db: Db, params: dict[str, object], field: str
    ) -> None:
        r = _start(call, REBUILD, params)

        assert_problem(r, 422, "validation_error")
        assert r.json()["errors"][0]["field"] == field
        _nothing_written(db)

    def test_an_admin_without_the_jobs_own_permission_is_a_403(
        self, call: Call, db: Db
    ) -> None:
        """`admin` holds `jobs:job.manage`, not the permission of `jobsprobe.other`."""
        r = _start(call, OTHER, {})

        assert_problem(r, 403, "permission_denied")
        _nothing_written(db)

    def test_support_cannot_start_even_a_job_it_holds_the_permission_of(
        self, stack: TestClient, staff: StaffFactory, db: Db
    ) -> None:
        helper = staff(stack, "helper", "support")

        r = _start(caller(stack, helper), OTHER, {})

        assert_problem(r, 403, "permission_denied")
        _nothing_written(db)

    def test_an_unknown_job_is_a_404(self, call: Call, db: Db) -> None:
        r = _start(call, "jobsprobe.record", {})

        assert_problem(r, 404, "admin_job_not_found")
        _nothing_written(db)

    def test_a_task_that_is_not_an_admin_job_cannot_be_started_by_name(
        self, call: Call, db: Db
    ) -> None:
        """Cron and mail tasks are tasks, not admin jobs."""
        for name in ("users.cleanup", "auth.send_token_email"):
            assert_problem(_start(call, name, {}), 404, "admin_job_not_found")
        _nothing_written(db)


def test_a_started_job_runs_in_the_worker_and_carries_the_request_id(
    stack: TestClient, worker: Worker, call: Call, db: Db
) -> None:
    r = _start(call, REBUILD, PARAMS)
    assert r.status_code == 202, r.text

    async def relay_and_settle() -> int:
        sent = await relay_dispatches_now(app_of(stack))
        await worker.settle()
        return sent

    assert call_in_app(stack, relay_and_settle) == 1

    assert RAN == ["rebuild:2026-01-01:50"]
    run = db.one(
        "SELECT status, request_id, module FROM job_runs WHERE task_name = :t",
        t=REBUILD,
    )
    assert run["status"] == "succeeded"
    assert run["module"] == "jobsprobe"
    assert run["request_id"] == r.headers["X-Request-ID"]
