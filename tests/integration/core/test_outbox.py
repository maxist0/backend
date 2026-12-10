"""The transactional outbox: publish, relay, inbox and cleanup on real Postgres.

A probe module with one topic and one subscribed task stands in for a
feature module; the relay runs on the app's loop with the inline broker.
"""

import logging
from collections.abc import Iterator
from datetime import timedelta

import psycopg
import pytest
from fastapi import APIRouter
from fastapi.testclient import TestClient
from sqlalchemy.engine import make_url
from taskiq import Context, TaskiqDepends

from app.core import (
    Module,
    Subscription,
    TaskDbSession,
    already_processed,
    publish,
    record_delivery,
    task,
)
from app.core.outbox import (
    delete_old_messages,
    oldest_unpublished_age,
    relay_pending,
)
from app.core.registry import Registry, build_registry
from tests.helpers import Db, app_of, call_in_app, log_events, unpublished_topics

TOPIC = "outbox_probe.happened"
RUNS: list[str] = []


class ProbeError(RuntimeError):
    """Raised by the probe task when a test asks it to fail."""


FAIL_NEXT: list[bool] = []


@task(task_name="outbox_probe.record")
async def probe_task(
    item_id: str,
    db: TaskDbSession = TaskiqDepends(),
    context: Context = TaskiqDepends(),
) -> None:
    """Record the run; fail once when the test asked for it."""
    if await already_processed(db, context):
        return
    if FAIL_NEXT:
        FAIL_NEXT.pop()
        raise ProbeError
    RUNS.append(item_id)
    await record_delivery(db, context)


PROBE = Module(
    name="outbox_probe",
    router=APIRouter(),
    topics=(TOPIC,),
    subscriptions=(Subscription(TOPIC, probe_task),),
)


@pytest.fixture(autouse=True)
def _reset_probe() -> Iterator[None]:
    RUNS.clear()
    FAIL_NEXT.clear()
    yield
    RUNS.clear()
    FAIL_NEXT.clear()


@pytest.fixture
def registry() -> Registry:
    return build_registry([PROBE])


def _publish(client: TestClient, item_id: str, *, commit: bool = True) -> None:
    """Publish one probe message in its own transaction."""
    factory = app_of(client).state.session_factory

    async def _run() -> None:
        async with factory() as db:
            await publish(db, TOPIC, item_id=item_id)
            if commit:
                await db.commit()
            else:
                await db.rollback()

    call_in_app(client, _run)


def _relay(client: TestClient, registry: Registry) -> int:
    factory = app_of(client).state.session_factory
    return call_in_app(client, lambda: relay_pending(factory, registry, batch_size=10))


def test_a_rolled_back_publisher_leaves_no_message(client: TestClient, db: Db) -> None:
    _publish(client, "a", commit=False)

    assert unpublished_topics(db) == []


def test_a_committed_message_waits_until_the_relay_runs(
    client: TestClient, db: Db, registry: Registry
) -> None:
    """The API may die right after its commit: nothing is lost."""
    _publish(client, "a")

    assert RUNS == []
    assert unpublished_topics(db) == [TOPIC]
    assert _relay(client, registry) == 1
    assert RUNS == ["a"]
    assert unpublished_topics(db) == []


def test_a_message_delivered_twice_runs_its_task_once(
    client: TestClient, db: Db, registry: Registry
) -> None:
    """Roadmap M0.3 acceptance: a relay crash before its commit resends."""
    _publish(client, "a")
    _relay(client, registry)

    db.execute("UPDATE outbox SET published_at = NULL")
    _relay(client, registry)

    assert RUNS == ["a"]


def test_a_failed_run_is_not_recorded_so_the_next_delivery_runs(
    client: TestClient, db: Db, registry: Registry
) -> None:
    """A retry carries the same message id; it must not be skipped."""
    FAIL_NEXT.append(True)
    _publish(client, "a")
    _relay(client, registry)
    app_of(client).state.broker.result_backend.results.clear()  # the expected failure
    assert db.scalar("SELECT count(*) FROM inbox") == 0

    db.execute("UPDATE outbox SET published_at = NULL")
    _relay(client, registry)

    assert RUNS == ["a"]
    assert db.scalar("SELECT count(*) FROM inbox") == 1


def test_a_direct_kiq_after_a_relay_round_is_not_taken_for_a_redelivery(
    client: TestClient, registry: Registry
) -> None:
    """Taskiq's shared-task kicker hands out the task's own labels dict."""
    _publish(client, "a")
    _relay(client, registry)

    assert "outbox_message_id" not in probe_task.labels
    call_in_app(client, lambda: probe_task.kiq("b"))
    assert RUNS == ["a", "b"]


def test_a_topic_without_subscriber_is_logged_and_does_not_block(
    client: TestClient, db: Db, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.ERROR)
    _publish(client, "a")

    assert _relay(client, build_registry([])) == 1

    assert unpublished_topics(db) == []
    [event] = log_events(caplog, "outbox.no_subscriber")
    assert event["topic"] == TOPIC


def test_publish_notifies_the_relay_on_commit(client: TestClient) -> None:
    """The relay's LISTEN wakes at the commit, not at the poll interval."""
    url = make_url(app_of(client).state.settings.DATABASE_URL).set(
        drivername="postgresql"
    )
    with psycopg.connect(
        url.render_as_string(hide_password=False), autocommit=True
    ) as listener:
        listener.execute("LISTEN outbox")
        _publish(client, "a", commit=False)
        assert list(listener.notifies(timeout=0.5, stop_after=1)) == []

        _publish(client, "b")

        [notification] = list(listener.notifies(timeout=5, stop_after=1))
    assert notification.channel == "outbox"


def test_the_lag_is_the_age_of_the_oldest_unsent_message(
    client: TestClient, db: Db, registry: Registry
) -> None:
    factory = app_of(client).state.session_factory

    async def _lag() -> float:
        async with factory() as session:
            return await oldest_unpublished_age(session)

    _publish(client, "a")
    db.execute("UPDATE outbox SET created_at = now() - interval '1 minute'")
    assert call_in_app(client, _lag) >= 60

    _relay(client, registry)
    assert call_in_app(client, _lag) == 0


def test_cleanup_deletes_only_old_sent_messages_and_old_inbox_rows(
    client: TestClient, db: Db, registry: Registry
) -> None:
    _publish(client, "old")
    _relay(client, registry)
    db.execute(
        "UPDATE outbox SET published_at = now() - interval '9 days'; "
        "UPDATE inbox SET processed_at = now() - interval '9 days'"
    )
    _publish(client, "unsent")
    factory = app_of(client).state.session_factory

    async def _cleanup() -> tuple[int, int]:
        async with factory() as session:
            return await delete_old_messages(session, timedelta(days=7))

    assert call_in_app(client, _cleanup) == (1, 1)
    assert unpublished_topics(db) == [TOPIC]
    assert db.scalar("SELECT count(*) FROM inbox") == 0
