"""Paused tasks in a worker: skipped, forced past, expired, and how a pause arrives.

The pause rows are written as the `jobs` module writes them; the control
channel (`announce_pauses_changed`) carries the change to the worker's
snapshot as in production.
"""

from fastapi.testclient import TestClient

from app.core.jobs import announce_pauses_changed, is_paused
from app.core.tasks import FORCE_LABEL
from app.modules.jobs.tasks import end_expired_pauses_task
from tests.helpers import Db, audit_changes, call_in_app
from tests.jobs_harness import RAN, Worker, tick_task, wait_until

TICK = "jobsprobe.tick"


def _pause(
    stack: TestClient, db: Db, *, until: str | None = None, task: str = TICK
) -> None:
    """Write a pause as the module does and let the process follow it."""
    db.execute(
        "INSERT INTO job_pauses (task_name, reason_category, until) "
        "VALUES (:t, 'maintenance', now() + CAST(:until AS interval))",
        t=task,
        until=until,
    )
    call_in_app(stack, announce_pauses_changed)


def _send_tick(
    stack: TestClient, worker: Worker, labels: dict[str, object] | None = None
) -> None:
    async def go() -> None:
        await worker.send(tick_task, labels=labels)
        await worker.settle()

    call_in_app(stack, go)


def test_a_paused_task_is_skipped_and_recorded_without_a_dead_letter(
    stack: TestClient, worker: Worker, db: Db
) -> None:
    _pause(stack, db)
    wait_until(stack, lambda: is_paused(TICK))

    _send_tick(stack, worker)

    assert RAN == []
    assert db.one("SELECT status FROM job_runs")["status"] == "skipped_paused"
    assert db.scalar("SELECT count(*) FROM dead_letters") == 0


def test_a_run_now_message_passes_the_pause(
    stack: TestClient, worker: Worker, db: Db
) -> None:
    _pause(stack, db)
    wait_until(stack, lambda: is_paused(TICK))

    _send_tick(stack, worker, labels={FORCE_LABEL: "true"})

    assert RAN == ["tick"]
    assert db.one("SELECT status FROM job_runs")["status"] == "succeeded"


def test_a_pause_only_stops_its_own_task(
    stack: TestClient, worker: Worker, db: Db
) -> None:
    _pause(stack, db, task="jobsprobe.other")
    wait_until(stack, lambda: is_paused("jobsprobe.other"))

    _send_tick(stack, worker)

    assert RAN == ["tick"]


def test_a_pause_past_its_end_no_longer_skips(
    stack: TestClient, worker: Worker, db: Db
) -> None:
    """The row is still there (the cron has not run) but does not count."""
    _pause(stack, db, until="-5 minutes")
    wait_until(stack, lambda: not is_paused(TICK))

    _send_tick(stack, worker)

    assert RAN == ["tick"]
    assert db.scalar("SELECT count(*) FROM job_pauses") == 1


class TestEndOfExpiredPauses:
    def test_the_cron_deletes_expired_pauses_and_audits_each_as_the_system(
        self, stack: TestClient, worker: Worker, db: Db
    ) -> None:
        _pause(stack, db, until="-5 minutes")
        db.execute(
            "INSERT INTO job_pauses (task_name, reason_category, until) "
            "VALUES ('jobsprobe.other', 'maintenance', now() + interval '1 hour')"
        )
        db.execute(
            "INSERT INTO job_pauses (task_name, reason_category) "
            "VALUES ('jobsprobe.rebuild', 'maintenance')"
        )

        async def go() -> None:
            await end_expired_pauses_task.kiq()
            await worker.settle()

        call_in_app(stack, go)

        left = {row["task_name"] for row in db.rows("SELECT task_name FROM job_pauses")}
        assert left == {"jobsprobe.other", "jobsprobe.rebuild"}
        [event] = audit_changes(db, "jobs.schedule_resumed")
        assert event["actor_type"] == "system"
        assert event["details"]["expired"] is True
        assert event["details"]["task_name"] == TICK
        assert event["reason"] is None
        run = db.one("SELECT status, summary FROM job_runs")
        assert (run["status"], run["summary"]) == ("succeeded", {"pauses_ended": 1})

    def test_a_second_run_finds_nothing_to_end(
        self, stack: TestClient, worker: Worker, db: Db
    ) -> None:
        _pause(stack, db, until="-5 minutes")

        async def go() -> None:
            await end_expired_pauses_task.kiq()
            await end_expired_pauses_task.kiq()
            await worker.settle()

        call_in_app(stack, go)

        assert len(audit_changes(db, "jobs.schedule_resumed")) == 1
