"""Admin dispatches: a row in the caller's transaction, sent by the relay.

The messages are read from the real task stream; no worker consumes them.
"""

import json
import uuid
from typing import Any

import pytest
import structlog
from fastapi.testclient import TestClient
from taskiq.exceptions import SendTaskError

from app.core.jobs import DispatchKind, dispatch_task
from app.core.tasks import (
    DEADLINE_LABEL,
    FORCE_LABEL,
    REQUEST_ID_LABEL,
    TASK_STREAM,
)
from tests.helpers import (
    Db,
    app_of,
    break_broker,
    call_in_app,
    relay_dispatches_now,
)

TASK = "jobsprobe.record"


def _dispatch(
    client: TestClient,
    kind: DispatchKind = DispatchKind.RUN_NOW,
    *,
    task_name: str = TASK,
    kwargs: dict[str, object] | None = None,
    labels: dict[str, str] | None = None,
    commit: bool = True,
) -> uuid.UUID:
    """Write a dispatch in its own transaction, as a service does."""

    async def go() -> uuid.UUID:
        async with app_of(client).state.session_factory() as db:
            dispatch_id = await dispatch_task(
                db, kind, task_name, kwargs or {}, actor_id=None, labels=labels
            )
            if commit:
                await db.commit()
            return dispatch_id

    return call_in_app(client, go)


def _relay(client: TestClient) -> int:
    return call_in_app(client, lambda: relay_dispatches_now(app_of(client)))


def _stream_messages(client: TestClient) -> list[dict[str, Any]]:
    """The messages in the task stream, parsed."""

    async def go() -> list[dict[str, Any]]:
        redis = app_of(client).state.state_redis
        entries = await redis.xrange(TASK_STREAM)
        return [json.loads(fields["data"]) for _, fields in entries]

    return [m for m in call_in_app(client, go) if m["task_name"] == TASK]


def test_a_dispatch_is_not_sent_before_the_relay_runs(
    stack: TestClient, db: Db
) -> None:
    _dispatch(stack, kwargs={"label": "x"})

    row = db.one("SELECT kind, task_name, kwargs, dispatched_at FROM job_dispatches")
    assert row["kind"] == "run_now"
    assert row["kwargs"] == {"label": "x"}
    assert row["dispatched_at"] is None
    assert _stream_messages(stack) == []


def test_the_relay_sends_a_dispatch_once_and_marks_it_sent(
    stack: TestClient, db: Db
) -> None:
    _dispatch(stack, kwargs={"label": "x"})

    assert _relay(stack) == 1
    assert _relay(stack) == 0

    messages = _stream_messages(stack)
    assert len(messages) == 1
    assert messages[0]["kwargs"] == {"label": "x"}
    assert db.one("SELECT dispatched_at FROM job_dispatches")["dispatched_at"]


def test_a_rolled_back_caller_leaves_no_dispatch(stack: TestClient, db: Db) -> None:
    _dispatch(stack, commit=False)

    assert db.scalar("SELECT count(*) FROM job_dispatches") == 0
    assert _relay(stack) == 0
    assert _stream_messages(stack) == []


def test_run_now_forces_past_a_pause_and_a_replay_does_not(
    stack: TestClient, db: Db
) -> None:
    _dispatch(stack, DispatchKind.RUN_NOW)
    _dispatch(stack, DispatchKind.REPLAY, labels={"outbox_message_id": "m-1"})
    _relay(stack)

    labels = {
        m["labels"].get("outbox_message_id"): m["labels"]
        for m in _stream_messages(stack)
    }
    assert labels[None][FORCE_LABEL] == "true"
    assert FORCE_LABEL not in labels["m-1"]
    assert db.scalar("SELECT count(*) FROM job_dispatches") == 2


def test_every_message_gets_a_fresh_deadline(stack: TestClient) -> None:
    _dispatch(stack)
    _relay(stack)

    (message,) = _stream_messages(stack)
    assert int(message["labels"][DEADLINE_LABEL]) > 0


def test_the_request_id_of_the_log_context_travels_with_the_message(
    stack: TestClient,
) -> None:
    structlog.contextvars.bind_contextvars(request_id="req-dispatch-1")
    try:
        _dispatch(stack)
    finally:
        structlog.contextvars.unbind_contextvars("request_id")
    _relay(stack)

    (message,) = _stream_messages(stack)
    assert message["labels"][REQUEST_ID_LABEL] == "req-dispatch-1"


def test_a_label_carrying_a_request_id_wins_over_the_context(
    stack: TestClient,
) -> None:
    structlog.contextvars.bind_contextvars(request_id="req-context")
    try:
        _dispatch(stack, DispatchKind.REPLAY, labels={REQUEST_ID_LABEL: "req-original"})
    finally:
        structlog.contextvars.unbind_contextvars("request_id")
    _relay(stack)

    (message,) = _stream_messages(stack)
    assert message["labels"][REQUEST_ID_LABEL] == "req-original"


def test_an_unknown_task_raises_and_writes_nothing(stack: TestClient, db: Db) -> None:
    with pytest.raises(LookupError):
        _dispatch(stack, task_name="jobsprobe.does_not_exist")

    assert db.scalar("SELECT count(*) FROM job_dispatches") == 0


def test_a_broker_outage_keeps_the_dispatch_for_a_later_round(
    stack: TestClient, db: Db
) -> None:
    _dispatch(stack)
    repair = break_broker(stack)

    with pytest.raises(SendTaskError):
        _relay(stack)
    assert db.one("SELECT dispatched_at FROM job_dispatches")["dispatched_at"] is None

    repair()
    assert _relay(stack) == 1
    assert len(_stream_messages(stack)) == 1
    assert db.one("SELECT dispatched_at FROM job_dispatches")["dispatched_at"]


def test_a_stored_dispatch_of_a_removed_task_is_marked_sent_and_sends_nothing(
    stack: TestClient, db: Db
) -> None:
    db.execute(
        "INSERT INTO job_dispatches (id, kind, task_name, kwargs, labels) "
        "VALUES (:id, 'run_now', 'jobsprobe.removed', '{}'::jsonb, '{}'::jsonb)",
        id=uuid.uuid7(),
    )

    assert _relay(stack) == 1

    assert db.one("SELECT dispatched_at FROM job_dispatches")["dispatched_at"]
    assert _stream_messages(stack) == []
