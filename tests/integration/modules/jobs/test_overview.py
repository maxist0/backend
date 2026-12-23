"""The overview page: PostgreSQL figures and the queue state from the broker's Redis."""

import asyncio
from collections.abc import Iterator
from datetime import datetime, timedelta
from itertools import pairwise
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.core.jobs import open_state_redis
from app.core.tasks import build_retry_source
from tests.helpers import (
    Db,
    app_of,
    call_in_app,
    insert_dead_letter,
    insert_job_run,
)
from tests.integration.modules.jobs.conftest import Call, Staff, StaffFactory, caller
from tests.jobs_harness import Worker, record_task


@pytest.fixture
def admin(client: TestClient, staff: StaffFactory) -> Staff:
    return staff(client, "root", "admin")


@pytest.fixture
def call(client: TestClient, admin: Staff) -> Call:
    return caller(client, admin)


def _seed_figures(db: Db) -> None:
    """3 succeeded and 3 failed runs in the last day, and noise that is not counted."""
    for _ in range(3):
        insert_job_run(db, status="succeeded")
    for status in ("failed", "timed_out", "dead_lettered"):
        insert_job_run(db, status=status)
    for status in ("retrying", "retrying", "skipped_paused", "skipped_disabled"):
        insert_job_run(db, status=status)
    insert_job_run(db, status="failed", started="-30 hours")
    insert_dead_letter(db)
    insert_dead_letter(db, status="replayed")
    db.execute(
        "INSERT INTO outbox (id, topic, payload, created_at) VALUES "
        "(CAST(:id AS uuid), 'jobsprobe.t', '{}', now() - interval '5 minutes')",
        id="0193e4a0-0000-7000-8000-0000000000aa",
    )


def _assert_figures(body: dict[str, Any]) -> None:
    assert body["dead_letters_open"] == 1
    assert body["failure_rate_24h"] == 0.5
    outbox = body["outbox"]
    assert outbox["unpublished"] == 1
    assert outbox["oldest_age_seconds"] >= 200
    buckets = body["throughput"]
    assert len(buckets) == 24
    hours = [datetime.fromisoformat(b["hour"]) for b in buckets]
    assert [b - a for a, b in pairwise(hours)] == [timedelta(hours=1)] * 23
    assert sum(b["succeeded"] for b in buckets) == 3
    assert sum(b["failed"] for b in buckets) == 3


class TestFigures:
    def test_the_figures_come_from_the_run_records(self, call: Call, db: Db) -> None:
        _seed_figures(db)

        r = call("GET", "/overview")

        assert r.status_code == 200, r.text
        assert r.json()["state_available"] is True
        _assert_figures(r.json())

    def test_an_empty_system_answers_zeros(self, call: Call) -> None:
        body = call("GET", "/overview").json()

        assert body["dead_letters_open"] == 0
        assert body["failure_rate_24h"] == 0
        assert body["outbox"] == {"unpublished": 0, "oldest_age_seconds": 0}
        assert all(b["succeeded"] == b["failed"] == 0 for b in body["throughput"])
        assert body["queue"]["length"] == 0
        assert body["workers"] == []
        assert body["scheduler"] == {"instances": [], "warning": False}


class TestBrokerRedisDown:
    @pytest.fixture
    def broken_state_redis(self, client: TestClient) -> Iterator[None]:
        app = app_of(client)
        original = app.state.state_redis
        # A closed port: connecting is refused at once.
        app.state.state_redis = open_state_redis(
            get_settings().model_copy(
                update={"TASKIQ_BROKER_URL": "redis://127.0.0.1:1/1"}
            )
        )
        try:
            yield
        finally:
            broken = app.state.state_redis
            app.state.state_redis = original
            call_in_app(client, broken.aclose)

    @pytest.mark.usefixtures("broken_state_redis")
    def test_the_page_still_answers_with_the_postgresql_figures(
        self, call: Call, db: Db
    ) -> None:
        _seed_figures(db)

        r = call("GET", "/overview")

        assert r.status_code == 200, r.text
        body = r.json()
        assert body["state_available"] is False
        assert body["queue"] is None
        assert body["workers"] is None
        assert body["scheduler"] is None
        _assert_figures(body)

    @pytest.mark.usefixtures("broken_state_redis")
    def test_the_answer_does_not_name_the_redis_address_or_error(
        self, call: Call
    ) -> None:
        r = call("GET", "/overview")

        for leak in ("127.0.0.1", "Connection", "redis://"):
            assert leak not in r.text


class TestQueueState:
    def test_a_live_worker_shows_up(
        self, stack: TestClient, worker: Worker, staff: StaffFactory
    ) -> None:
        admin = staff(stack, "root", "admin")
        call = caller(stack, admin)

        call_in_app(stack, worker.wait_present)
        # The registration of `root` queued a mail the worker may still read.
        call_in_app(stack, worker.settle)

        body = call("GET", "/overview").json()

        assert body["state_available"] is True
        [live] = body["workers"]
        assert live["id"] == worker.presence.worker_id
        assert live["version"] == "test"
        assert body["queue"]["length"] == 0

    def test_a_message_nobody_has_read_is_queue_length(
        self, stack: TestClient, staff: StaffFactory
    ) -> None:
        admin = staff(stack, "root", "admin")
        before = caller(stack, admin)("GET", "/overview").json()["queue"]["length"]

        async def send() -> None:
            await record_task.kiq()

        call_in_app(stack, send)

        queue = caller(stack, admin)("GET", "/overview").json()["queue"]
        assert queue["length"] == before + 1
        assert queue["in_flight"] == 0

    def test_two_schedulers_are_a_warning(
        self, stack: TestClient, staff: StaffFactory
    ) -> None:
        admin = staff(stack, "root", "admin")

        async def tick() -> None:
            for instance_id in ("host-a:1", "host-b:2"):
                source = build_retry_source(get_settings())
                source._instance_id = instance_id  # noqa: SLF001 - two scheduler processes
                try:
                    await source.get_schedules()
                finally:
                    await source.shutdown()
            await asyncio.sleep(0)

        call_in_app(stack, tick)

        scheduler = caller(stack, admin)("GET", "/overview").json()["scheduler"]

        assert scheduler["warning"] is True
        assert [i["id"] for i in scheduler["instances"]] == ["host-a:1", "host-b:2"]
