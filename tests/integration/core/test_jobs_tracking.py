"""The worker's job tracking against real Redis and PostgreSQL.

A real receiver reads the stream the app's relay writes to; the tracking
middleware counts deliveries, gates the run and writes `job_runs` and
`dead_letters`. Every test names the one behaviour it proves; see ADR 0035.
"""

import uuid

from fastapi.testclient import TestClient
from prometheus_client import REGISTRY

from app.core import get_settings
from app.core.jobs.tracking import DELIVERY_KEY_PREFIX
from app.core.tasks import DEADLINE_LABEL
from tests.helpers import Db, call_in_app, declared_default, redis_from_env
from tests.jobs_harness import (
    ARGUMENT_MARKER,
    MESSAGE_MARKER,
    RAN,
    Worker,
    counts_task,
    fail_task,
    hang_task,
    record_task,
    transient_task,
)

MAX_DELIVERIES = int(str(declared_default("core.task_max_deliveries")))


def _dead_lettered(task_name: str, reason: str) -> float:
    return (
        REGISTRY.get_sample_value(
            "tasks_dead_lettered_total", {"task_name": task_name, "reason": reason}
        )
        or 0.0
    )


def _set_deliveries(task_id: str, attempt_index: int, count: int) -> None:
    with redis_from_env("TASKIQ_BROKER_URL") as r:
        r.set(f"{DELIVERY_KEY_PREFIX}:{task_id}:{attempt_index}", count)


def _send_and_settle(
    stack: TestClient, worker: Worker, target: object, **kwargs: object
) -> str:
    async def go() -> str:
        task_id = await worker.send(target, **kwargs)  # ty: ignore[invalid-argument-type]  # a decorated probe task
        await worker.settle()
        return task_id

    return call_in_app(stack, go)


class TestCrashLoop:
    """A message whose worker dies on every attempt must end, not loop."""

    def test_past_the_cap_the_body_does_not_run_and_the_message_is_acknowledged(
        self, stack: TestClient, worker: Worker, db: Db
    ) -> None:
        task_id = uuid.uuid4().hex
        _set_deliveries(task_id, 0, MAX_DELIVERIES)
        before = _dead_lettered("jobsprobe.record", "delivery_cap")

        async def go() -> tuple[int, int]:
            await worker.send(record_task, task_id=task_id)
            await worker.settle()
            return await worker.stream_state()

        stream = call_in_app(stack, go)

        assert RAN == []
        assert stream == (0, 0)
        run = db.one("SELECT status, delivery, attempt FROM job_runs")
        assert (run["status"], run["delivery"]) == (
            "dead_lettered",
            MAX_DELIVERIES + 1,
        )
        letter = db.one("SELECT reason, status, task_id FROM dead_letters")
        assert (letter["reason"], letter["status"], letter["task_id"]) == (
            "delivery_cap",
            "open",
            task_id,
        )
        assert _dead_lettered("jobsprobe.record", "delivery_cap") == before + 1

    def test_the_last_allowed_delivery_still_runs(
        self, stack: TestClient, worker: Worker, db: Db
    ) -> None:
        task_id = uuid.uuid4().hex
        _set_deliveries(task_id, 0, MAX_DELIVERIES - 1)

        async def go() -> None:
            await worker.send(record_task, task_id=task_id)
            await worker.settle()

        call_in_app(stack, go)

        assert RAN == ["run"]
        run = db.one("SELECT status, delivery FROM job_runs")
        assert (run["status"], run["delivery"]) == ("succeeded", MAX_DELIVERIES)
        assert db.scalar("SELECT count(*) FROM dead_letters") == 0

    def test_a_retry_counts_its_own_deliveries(
        self, stack: TestClient, worker: Worker, db: Db
    ) -> None:
        """The first attempt's redeliveries must not condemn its retry."""
        task_id = uuid.uuid4().hex
        _set_deliveries(task_id, 0, MAX_DELIVERIES + 50)

        async def go() -> None:
            await worker.send(record_task, task_id=task_id, labels={"_retries": 1})
            await worker.settle()

        call_in_app(stack, go)

        assert RAN == ["run"]
        run = db.one("SELECT status, delivery, attempt FROM job_runs")
        assert (run["status"], run["delivery"], run["attempt"]) == ("succeeded", 1, 2)

    def test_every_delivery_increments_a_counter_that_expires(
        self, stack: TestClient, worker: Worker
    ) -> None:
        task_id = uuid.uuid4().hex

        _send_and_settle(stack, worker, record_task, task_id=task_id)

        with redis_from_env("TASKIQ_BROKER_URL") as r:
            key = f"{DELIVERY_KEY_PREFIX}:{task_id}:0"
            assert r.get(key) == b"1"
            assert 0 < r.ttl(key) <= 86_400


class TestFinalOutcomes:
    def test_a_bug_is_a_dead_letter_at_once_with_its_arguments_but_no_message(
        self, stack: TestClient, worker: Worker, db: Db
    ) -> None:
        before = _dead_lettered("jobsprobe.fail", "failed")

        task_id = _send_and_settle(stack, worker, fail_task, secret=ARGUMENT_MARKER)

        run = db.one("SELECT status, error_type, attempt, task_id FROM job_runs")
        assert (run["status"], run["error_type"], run["attempt"]) == (
            "failed",
            "RuntimeError",
            1,
        )
        assert run["task_id"] == task_id
        letter = db.one("SELECT reason, error_type, attempts, kwargs FROM dead_letters")
        assert letter["reason"] == "failed"
        assert letter["kwargs"] == {"secret": ARGUMENT_MARKER}
        assert _dead_lettered("jobsprobe.fail", "failed") == before + 1

    def test_a_transient_error_with_retries_left_is_retrying_and_no_dead_letter(
        self, stack: TestClient, worker: Worker, db: Db
    ) -> None:
        _send_and_settle(stack, worker, transient_task)

        run = db.one("SELECT status, error_type FROM job_runs")
        assert (run["status"], run["error_type"]) == ("retrying", "TransientTaskError")
        assert db.scalar("SELECT count(*) FROM dead_letters") == 0
        with redis_from_env("TASKIQ_BROKER_URL") as r:
            assert len(r.keys("taskiq_retry:data:*")) == 1

    def test_exhausted_retries_are_a_dead_letter_with_the_attempt_count(
        self, stack: TestClient, worker: Worker, db: Db
    ) -> None:
        last = get_settings().TASKIQ_RETRY_COUNT

        _send_and_settle(stack, worker, transient_task, labels={"_retries": last})

        run = db.one("SELECT status, attempt FROM job_runs")
        assert (run["status"], run["attempt"]) == ("failed", last + 1)
        letter = db.one("SELECT reason, attempts FROM dead_letters")
        assert (letter["reason"], letter["attempts"]) == (
            "retries_exhausted",
            last + 1,
        )
        with redis_from_env("TASKIQ_BROKER_URL") as r:
            assert r.keys("taskiq_retry:data:*") == []

    def test_a_timeout_is_transient_and_retried(
        self, stack: TestClient, worker: Worker, db: Db
    ) -> None:
        _send_and_settle(stack, worker, hang_task)

        run = db.one("SELECT status, error_type FROM job_runs")
        assert (run["status"], run["error_type"]) == ("retrying", "TimeoutError")
        assert db.scalar("SELECT count(*) FROM dead_letters") == 0
        with redis_from_env("TASKIQ_BROKER_URL") as r:
            assert len(r.keys("taskiq_retry:data:*")) == 1

    def test_a_timeout_at_the_last_retry_is_timed_out_and_dead_lettered(
        self, stack: TestClient, worker: Worker, db: Db
    ) -> None:
        last = get_settings().TASKIQ_RETRY_COUNT

        _send_and_settle(stack, worker, hang_task, labels={"_retries": last})

        assert db.one("SELECT status FROM job_runs")["status"] == "timed_out"
        assert (
            db.one("SELECT reason FROM dead_letters")["reason"] == "retries_exhausted"
        )

    def test_a_message_past_its_deadline_is_expired_without_running(
        self, stack: TestClient, worker: Worker, db: Db
    ) -> None:
        before = _dead_lettered("jobsprobe.record", "expired")

        _send_and_settle(stack, worker, record_task, labels={DEADLINE_LABEL: 1})

        assert RAN == []
        assert db.one("SELECT status FROM job_runs")["status"] == "dead_lettered"
        letter = db.one("SELECT reason, labels FROM dead_letters")
        assert letter["reason"] == "expired"
        assert letter["labels"] == {DEADLINE_LABEL: "1"}
        assert _dead_lettered("jobsprobe.record", "expired") == before + 1

    def test_a_message_before_its_deadline_runs(
        self, stack: TestClient, worker: Worker, db: Db
    ) -> None:
        _send_and_settle(stack, worker, record_task)

        assert RAN == ["run"]
        assert db.one("SELECT status FROM job_runs")["status"] == "succeeded"


class TestWhatIsStored:
    def test_a_run_record_holds_neither_arguments_nor_error_messages(
        self, stack: TestClient, worker: Worker, db: Db
    ) -> None:
        _send_and_settle(stack, worker, fail_task, secret=ARGUMENT_MARKER)

        records = str(db.rows("SELECT * FROM job_runs")) + str(
            db.rows(
                "SELECT id, task_id, task_name, reason, error_type, labels "
                "FROM dead_letters"
            )
        )
        assert ARGUMENT_MARKER not in records
        assert MESSAGE_MARKER not in records
        assert db.one("SELECT error_type FROM job_runs")["error_type"] == "RuntimeError"

    def test_a_returned_count_dict_is_the_summary(
        self, stack: TestClient, worker: Worker, db: Db
    ) -> None:
        _send_and_settle(stack, worker, counts_task, dry_run=True)

        run = db.one("SELECT status, summary FROM job_runs")
        assert run["status"] == "succeeded"
        assert run["summary"] == {"checked": 3, "dry_run": 1}

    def test_a_task_that_returns_nothing_has_no_summary(
        self, stack: TestClient, worker: Worker, db: Db
    ) -> None:
        _send_and_settle(stack, worker, record_task)

        assert db.one("SELECT summary FROM job_runs")["summary"] is None


class TestRequestId:
    def test_the_id_of_a_request_reaches_the_run_record(
        self,
        stack: TestClient,
        worker: Worker,
        db: Db,
        captured_emails: object,  # noqa: ARG002 - registering sends a mail
    ) -> None:
        """Request, outbox row, relay label, task log context, run record."""
        r = stack.post(
            "/api/v1/auth/register",
            json={
                "username": "carla",
                "email": "carla@example.com",
                "password": "Password123!",
            },
            headers={"X-Request-ID": "req-trace-42"},
        )
        assert r.status_code == 201, r.text
        outbox = db.one("SELECT request_id, published_at FROM outbox")
        assert outbox["request_id"] == "req-trace-42"
        assert outbox["published_at"] is not None

        call_in_app(stack, worker.settle)

        run = db.one(
            "SELECT request_id, status, module, outbox_message_id FROM job_runs"
        )
        assert run["request_id"] == "req-trace-42"
        assert (run["status"], run["module"]) == ("succeeded", "auth")
        assert str(run["outbox_message_id"]) == str(
            db.one("SELECT id FROM outbox")["id"]
        )
