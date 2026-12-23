"""The daily cleanup of run records, dead letters and sent dispatches.

The cleanup runs in the real worker, so its counts also land in its own run
record (`job_runs.summary`).
"""

import uuid
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.core.jobs import jobs_cleanup_task
from tests.helpers import (
    Db,
    call_in_app,
    insert_dead_letter,
    insert_job_run,
    set_runtime_setting,
)
from tests.jobs_harness import Worker

CLEANUP = "maintenance.jobs_cleanup"


def _dispatch(db: Db, *, sent: str | None, dead_letter_id: str | None = None) -> str:
    """A dispatch row; `sent` is an interval from now(), None for one not sent yet."""
    dispatch_id = str(uuid.uuid7())
    db.execute(
        "INSERT INTO job_dispatches (id, kind, task_name, kwargs, labels, "
        "dead_letter_id, dispatched_at, created_at) VALUES (CAST(:id AS uuid), "
        "'replay', 'jobsprobe.record', '{}', '{}', CAST(:letter AS uuid), "
        "now() + CAST(:sent AS interval), now() + CAST(:created AS interval))",
        id=dispatch_id,
        letter=dead_letter_id,
        sent=sent,
        created=sent or "-1 minute",
    )
    return dispatch_id


def _run_cleanup(stack: TestClient, worker: Worker, **kwargs: Any) -> None:  # noqa: ANN401 - the task's keyword arguments
    async def go() -> None:
        await jobs_cleanup_task.kiq(**kwargs)
        await worker.settle()

    call_in_app(stack, go)


def _summary(db: Db) -> dict[str, int]:
    row = db.rows(
        "SELECT summary FROM job_runs WHERE task_name = :t "
        "ORDER BY started_at DESC LIMIT 1",
        t=CLEANUP,
    )[0]
    summary: dict[str, int] = row["summary"]
    return summary


def _ids(db: Db, table: str) -> set[str]:
    return {str(row["id"]) for row in db.rows(f"SELECT id FROM {table}")}


def test_runs_older_than_30_days_and_dead_letters_older_than_90_are_deleted(
    stack: TestClient, worker: Worker, db: Db
) -> None:
    old_run = insert_job_run(db, started="-31 days")
    new_run = insert_job_run(db, started="-29 days")
    old_open = insert_dead_letter(db, created="-91 days")
    old_replayed = insert_dead_letter(db, created="-91 days", status="replayed")
    new_letter = insert_dead_letter(db, created="-89 days")

    _run_cleanup(stack, worker)

    assert old_run not in _ids(db, "job_runs")
    assert new_run in _ids(db, "job_runs")
    left = _ids(db, "dead_letters")
    assert left == {new_letter}
    assert {old_open, old_replayed}.isdisjoint(left)
    assert _summary(db) == {
        "job_runs_deleted": 1,
        "job_dispatches_deleted": 0,
        "dead_letters_deleted": 2,
        "dry_run": 0,
    }


def test_a_replay_dispatch_outlives_its_deleted_dead_letter_with_the_link_cleared(
    stack: TestClient, worker: Worker, db: Db
) -> None:
    letter = insert_dead_letter(db, created="-91 days", status="replayed")
    recent = _dispatch(db, sent="-1 day", dead_letter_id=letter)

    _run_cleanup(stack, worker)

    assert db.scalar("SELECT count(*) FROM dead_letters") == 0
    row = db.one("SELECT id, dead_letter_id FROM job_dispatches")
    assert str(row["id"]) == recent
    assert row["dead_letter_id"] is None


def test_old_sent_dispatches_go_and_unsent_ones_stay(
    stack: TestClient, worker: Worker, db: Db
) -> None:
    _dispatch(db, sent="-31 days")
    fresh = _dispatch(db, sent="-1 day")
    unsent = _dispatch(db, sent=None)
    db.execute(
        "UPDATE job_dispatches SET created_at = now() - interval '40 days' "
        "WHERE id = CAST(:id AS uuid)",
        id=unsent,
    )

    _run_cleanup(stack, worker)

    assert _ids(db, "job_dispatches") == {fresh, unsent}


def test_a_large_backlog_is_deleted_in_batches(
    stack: TestClient,
    worker: Worker,
    db: Db,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("app.core.jobs.cleanup.CLEANUP_BATCH_SIZE", 3)
    for _ in range(8):
        insert_job_run(db, started="-40 days")

    _run_cleanup(stack, worker)

    assert (
        db.scalar(
            "SELECT count(*) FROM job_runs "
            "WHERE started_at < now() - interval '30 days'"
        )
        == 0
    )
    assert _summary(db)["job_runs_deleted"] == 8


def test_a_dry_run_counts_the_same_and_deletes_nothing(
    stack: TestClient, worker: Worker, db: Db
) -> None:
    insert_job_run(db, started="-31 days")
    insert_dead_letter(db, created="-91 days")
    insert_dead_letter(db, created="-91 days", status="discarded")
    _dispatch(db, sent="-31 days")

    _run_cleanup(stack, worker, dry_run=True)

    assert db.scalar("SELECT count(*) FROM dead_letters") == 2
    assert db.scalar("SELECT count(*) FROM job_dispatches") == 1
    # The old run is still there next to the cleanup's own record.
    assert (
        db.scalar("SELECT count(*) FROM job_runs WHERE task_name <> :t", t=CLEANUP) == 1
    )
    dry = _summary(db)
    assert dry == {
        "job_runs_deleted": 1,
        "job_dispatches_deleted": 1,
        "dead_letters_deleted": 2,
        "dry_run": 1,
    }

    _run_cleanup(stack, worker)

    assert {**_summary(db), "dry_run": 1} == dry
    assert db.scalar("SELECT count(*) FROM dead_letters") == 0


def test_a_second_run_finds_nothing_left(
    stack: TestClient, worker: Worker, db: Db
) -> None:
    insert_dead_letter(db, created="-91 days")

    _run_cleanup(stack, worker)
    _run_cleanup(stack, worker)

    assert _summary(db)["dead_letters_deleted"] == 0


def test_the_retention_settings_move_the_cut(
    stack: TestClient, worker: Worker, db: Db
) -> None:
    kept_by_default = insert_job_run(db, started="-15 days")
    letter = insert_dead_letter(db, created="-40 days")
    set_runtime_setting(stack, db, "core.job_run_retention_days", 10)
    set_runtime_setting(stack, db, "core.dead_letter_retention_days", 30)

    _run_cleanup(stack, worker)

    assert kept_by_default not in _ids(db, "job_runs")
    assert letter not in _ids(db, "dead_letters")
