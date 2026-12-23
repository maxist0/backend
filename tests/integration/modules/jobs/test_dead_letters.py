"""Dead letters: list, read, replay (single and bulk), discard.

A replay is the one recovery path for a message that failed for good, so it
is tested through the whole chain: the route writes a dispatch row and an
audit event in one transaction, the relay sends the message with the
original outbox message id, and the task's inbox check still drops a
message that did succeed after all.
"""

import json
import uuid
from typing import Any

import pytest
from fastapi.testclient import TestClient
from httpx2 import Response

from app.modules.jobs.schemas import BULK_REPLAY_LIMIT
from tests.helpers import (
    CapturedEmails,
    Db,
    app_of,
    assert_problem,
    assert_replayed,
    audit_changes,
    call_in_app,
    insert_dead_letter,
    insert_job_run,
    keyed,
    new_idempotency_key,
    relay_dispatches_now,
    run_parallel,
)
from tests.integration.modules.jobs.conftest import (
    REASON,
    REASON_TEXT,
    Call,
    Staff,
    StaffFactory,
    caller,
)

MAIL_TASK = "auth.send_token_email"
BODY = {"reason": REASON}


@pytest.fixture
def admin(client: TestClient, staff: StaffFactory) -> Staff:
    return staff(client, "root", "admin")


@pytest.fixture
def call(client: TestClient, admin: Staff) -> Call:
    return caller(client, admin)


def _dispatches(db: Db) -> list[dict[str, Any]]:
    return [
        dict(row)
        for row in db.rows(
            "SELECT id, kind, task_name, kwargs, labels, actor_id, dead_letter_id, "
            "dispatched_at FROM job_dispatches ORDER BY id"
        )
    ]


def _status(db: Db, letter_id: str) -> str:
    return str(
        db.one(
            "SELECT status FROM dead_letters WHERE id = CAST(:i AS uuid)", i=letter_id
        )["status"]
    )


class TestReplayChain:
    """A dead letter of a verification mail, replayed through the real task."""

    @pytest.fixture
    def failed_mail(
        self,
        client: TestClient,
        db: Db,
        captured_emails: CapturedEmails,
    ) -> tuple[str, str]:
        """A user whose verification mail went out once; the dead letter names it."""
        r = client.post(
            "/api/v1/auth/register",
            json={
                "username": "carla",
                "email": "carla@example.com",
                "password": "Password123!",
            },
        )
        assert r.status_code == 201, r.text
        assert len(captured_emails.to("carla@example.com")) == 1
        message = db.one("SELECT id, payload FROM outbox ORDER BY id DESC LIMIT 1")
        letter = insert_dead_letter(
            db,
            task_name=MAIL_TASK,
            kwargs=dict(message["payload"]),
            labels={"outbox_message_id": str(message["id"]), "request_id": "req-old"},
        )
        return str(message["id"]), letter

    def test_a_message_that_never_succeeded_is_sent_again(
        self,
        client: TestClient,
        call: Call,
        db: Db,
        captured_emails: CapturedEmails,
        failed_mail: tuple[str, str],
    ) -> None:
        message_id, letter = failed_mail
        db.execute(
            "DELETE FROM inbox WHERE message_id = CAST(:m AS uuid)", m=message_id
        )

        r = call("POST", f"/dead-letters/{letter}/replay", json=BODY)
        assert r.status_code == 200, r.text
        # The route only wrote the request; the relay sends it after the commit.
        assert len(captured_emails.to("carla@example.com")) == 1
        [pending] = _dispatches(db)
        assert pending["dispatched_at"] is None
        sent = call_in_app(client, lambda: relay_dispatches_now(app_of(client)))

        assert sent == 1
        assert len(captured_emails.to("carla@example.com")) == 2
        assert _dispatches(db)[0]["dispatched_at"] is not None
        inbox = db.one(
            "SELECT message_id FROM inbox WHERE message_id = CAST(:m AS uuid)",
            m=message_id,
        )
        assert str(inbox["message_id"]) == message_id

    def test_a_message_that_did_succeed_after_all_is_dropped_by_the_inbox(
        self,
        client: TestClient,
        call: Call,
        db: Db,
        captured_emails: CapturedEmails,
        failed_mail: tuple[str, str],
    ) -> None:
        """The replay keeps the outbox message id, else the mail would go twice."""
        message_id, letter = failed_mail
        assert (
            db.scalar(
                "SELECT count(*) FROM inbox WHERE message_id = CAST(:m AS uuid)",
                m=message_id,
            )
            == 1
        )

        assert (
            call("POST", f"/dead-letters/{letter}/replay", json=BODY).status_code == 200
        )
        call_in_app(client, lambda: relay_dispatches_now(app_of(client)))

        assert len(captured_emails.to("carla@example.com")) == 1
        assert _dispatches(db)[0]["dispatched_at"] is not None

    def test_the_dispatch_keeps_the_original_labels_and_arguments(
        self, call: Call, db: Db, failed_mail: tuple[str, str]
    ) -> None:
        message_id, letter = failed_mail

        call("POST", f"/dead-letters/{letter}/replay", json=BODY)

        [dispatch] = _dispatches(db)
        assert dispatch["kind"] == "replay"
        assert dispatch["task_name"] == MAIL_TASK
        assert dispatch["labels"] == {
            "outbox_message_id": message_id,
            "request_id": "req-old",
        }
        assert str(dispatch["dead_letter_id"]) == letter
        assert set(dispatch["kwargs"]) == {"token_id"}


class TestReplay:
    def test_the_dead_letter_the_dispatch_and_the_audit_event_change_together(
        self,
        call: Call,
        admin: Staff,
        db: Db,
    ) -> None:
        letter = insert_dead_letter(db)

        r = call("POST", f"/dead-letters/{letter}/replay", json=BODY)

        assert r.status_code == 200, r.text
        body = r.json()
        assert body["status"] == "replayed"
        assert body["resolved_by"] == admin.id
        assert body["resolved_at"] is not None
        [event] = audit_changes(db, "jobs.dead_letter_replayed")
        details = event["details"]
        assert details["dead_letter_id"] == letter
        assert details["task_name"] == "users.send_token_email"
        assert details["bulk"] is False
        assert details["reason_category"] == "incident"
        assert details["dispatch_id"] == str(_dispatches(db)[0]["id"])
        assert event["actor_type"] == "admin"
        assert event["reason"] == REASON_TEXT
        assert event["ip_address"] is not None
        assert REASON_TEXT not in json.dumps(details)

    def test_a_failure_after_the_dispatch_rolls_everything_back(
        self,
        monkeypatch: pytest.MonkeyPatch,
        call: Call,
        db: Db,
    ) -> None:
        """No dispatch without its status change and its audit event."""
        letter = insert_dead_letter(db)

        async def broken(*_: object, **__: object) -> None:
            raise RuntimeError("audit store down")

        monkeypatch.setattr(
            "app.modules.jobs.service.dead_letters.record_audit", broken
        )
        r = call("POST", f"/dead-letters/{letter}/replay", json=BODY)

        assert r.status_code == 500
        assert "audit store down" not in r.text
        assert _status(db, letter) == "open"
        assert _dispatches(db) == []
        assert audit_changes(db, "jobs.dead_letter_replayed") == []

    @pytest.mark.parametrize("state", ["replayed", "discarded"])
    @pytest.mark.parametrize("action", ["replay", "discard"])
    def test_a_resolved_dead_letter_is_a_409_and_changes_nothing(
        self, call: Call, db: Db, state: str, action: str
    ) -> None:
        letter = insert_dead_letter(db, status=state)

        r = call("POST", f"/dead-letters/{letter}/{action}", json=BODY)

        assert_problem(r, 409, "dead_letter_not_open")
        assert r.headers["content-type"].startswith("application/problem+json")
        assert r.json()["request_id"]
        assert _status(db, letter) == state
        assert _dispatches(db) == []
        assert (
            db.scalar(
                "SELECT count(*) FROM audit_events WHERE event_type LIKE 'jobs.%'"
            )
            == 0
        )

    @pytest.mark.parametrize("action", ["replay", "discard"])
    def test_an_unknown_dead_letter_is_a_404(self, call: Call, action: str) -> None:
        r = call("POST", f"/dead-letters/{uuid.uuid4()}/{action}", json=BODY)

        assert_problem(r, 404, "dead_letter_not_found")

    def test_a_task_that_no_longer_exists_is_a_409_and_the_letter_stays_open(
        self, call: Call, db: Db
    ) -> None:
        letter = insert_dead_letter(db, task_name="removed.task")

        r = call("POST", f"/dead-letters/{letter}/replay", json=BODY)

        assert_problem(r, 409, "dead_letter_task_unknown")
        assert _status(db, letter) == "open"
        assert _dispatches(db) == []
        assert audit_changes(db, "jobs.dead_letter_replayed") == []

    def test_two_replays_at_once_send_one_message(
        self, client: TestClient, admin: Staff, db: Db
    ) -> None:
        letter = insert_dead_letter(db)

        def replay(_: int) -> int:
            return caller(client, admin)(
                "POST", f"/dead-letters/{letter}/replay", json=BODY
            ).status_code

        statuses = sorted(run_parallel(2, replay))

        assert statuses == [200, 409]
        assert len(_dispatches(db)) == 1
        assert len(audit_changes(db, "jobs.dead_letter_replayed")) == 1

    def test_a_retried_request_with_the_same_key_is_answered_from_the_first(
        self, call: Call, db: Db
    ) -> None:
        letter = insert_dead_letter(db)
        key = new_idempotency_key()

        first = call(
            "POST", f"/dead-letters/{letter}/replay", json=BODY, headers=keyed(key)
        )
        retry = call(
            "POST", f"/dead-letters/{letter}/replay", json=BODY, headers=keyed(key)
        )

        assert first.status_code == 200
        assert_replayed(first, retry)
        assert len(_dispatches(db)) == 1
        assert len(audit_changes(db, "jobs.dead_letter_replayed")) == 1


class TestDiscard:
    def test_it_closes_the_letter_audits_it_and_sends_nothing(
        self, call: Call, admin: Staff, db: Db
    ) -> None:
        letter = insert_dead_letter(db)

        r = call("POST", f"/dead-letters/{letter}/discard", json=BODY)

        assert r.status_code == 200, r.text
        assert r.json()["status"] == "discarded"
        assert r.json()["resolved_by"] == admin.id
        assert _dispatches(db) == []
        [event] = audit_changes(db, "jobs.dead_letter_discarded")
        assert event["details"]["dead_letter_id"] == letter
        assert event["details"]["reason_category"] == "incident"
        assert event["reason"] == REASON_TEXT
        assert REASON_TEXT not in json.dumps(event["details"])

    def test_a_discarded_letter_cannot_be_replayed(self, call: Call, db: Db) -> None:
        letter = insert_dead_letter(db)
        call("POST", f"/dead-letters/{letter}/discard", json=BODY)

        r = call("POST", f"/dead-letters/{letter}/replay", json=BODY)

        assert_problem(r, 409, "dead_letter_not_open")
        assert _dispatches(db) == []


class TestBulkReplay:
    def test_at_most_one_hundred_oldest_first_and_the_rest_on_the_next_call(
        self, call: Call, db: Db
    ) -> None:
        letters = [insert_dead_letter(db) for _ in range(BULK_REPLAY_LIMIT + 5)]

        first = call(
            "POST",
            "/dead-letters/replay",
            json={"task_name": "users.send_token_email", **BODY},
        )

        assert first.json() == {"replayed": BULK_REPLAY_LIMIT}
        assert len(_dispatches(db)) == BULK_REPLAY_LIMIT
        assert len(audit_changes(db, "jobs.dead_letter_replayed")) == BULK_REPLAY_LIMIT
        open_ids = {
            str(row["id"])
            for row in db.rows("SELECT id FROM dead_letters WHERE status = 'open'")
        }
        assert open_ids == set(letters[BULK_REPLAY_LIMIT:])
        second = call(
            "POST",
            "/dead-letters/replay",
            json={"task_name": "users.send_token_email", **BODY},
        )
        assert second.json() == {"replayed": 5}
        third = call(
            "POST",
            "/dead-letters/replay",
            json={"task_name": "users.send_token_email", **BODY},
        )
        assert third.json() == {"replayed": 0}
        assert len(_dispatches(db)) == BULK_REPLAY_LIMIT + 5

    def test_only_open_letters_of_that_task_are_sent(self, call: Call, db: Db) -> None:
        mine = insert_dead_letter(db)
        insert_dead_letter(db, status="discarded")
        insert_dead_letter(db, status="replayed")
        other = insert_dead_letter(db, task_name="users.send_mfa_enabled_notice")

        r = call(
            "POST",
            "/dead-letters/replay",
            json={"task_name": "users.send_token_email", **BODY},
        )

        assert r.json() == {"replayed": 1}
        [dispatch] = _dispatches(db)
        assert str(dispatch["dead_letter_id"]) == mine
        assert _status(db, other) == "open"
        [event] = audit_changes(db, "jobs.dead_letter_replayed")
        assert event["details"]["bulk"] is True

    def test_an_undeclared_task_is_a_404_and_sends_nothing(
        self, call: Call, db: Db
    ) -> None:
        insert_dead_letter(db, task_name="removed.task")

        r = call(
            "POST", "/dead-letters/replay", json={"task_name": "removed.task", **BODY}
        )

        assert_problem(r, 404, "task_not_found")
        assert _dispatches(db) == []


class TestReading:
    def test_the_list_filters_and_pages_newest_first(self, call: Call, db: Db) -> None:
        old = insert_dead_letter(db, reason="failed")
        mid = insert_dead_letter(db, reason="expired", task_name="users.cleanup")
        new = insert_dead_letter(db, reason="failed", status="discarded")

        everything = call("GET", "/dead-letters")
        failed = call("GET", "/dead-letters", params={"reason": "failed"})
        open_ones = call("GET", "/dead-letters", params={"status": "open"})
        cleanup = call("GET", "/dead-letters", params={"task_name": "users.cleanup"})
        first = call("GET", "/dead-letters", params={"limit": 2})
        second = call(
            "GET",
            "/dead-letters",
            params={"limit": 2, "cursor": first.json()["next_cursor"]},
        )

        def ids(r: Response) -> list[str]:
            return [item["id"] for item in r.json()["items"]]

        assert ids(everything) == [new, mid, old]
        assert ids(failed) == [new, old]
        assert ids(open_ones) == [mid, old]
        assert ids(cleanup) == [mid]
        assert ids(first) == [new, mid]
        assert ids(second) == [old]
        assert second.json()["next_cursor"] is None

    def test_one_letter_carries_its_arguments_and_module(
        self, call: Call, db: Db
    ) -> None:
        letter = insert_dead_letter(db, kwargs={"token_id": "abc"})

        r = call("GET", f"/dead-letters/{letter}")

        assert r.status_code == 200, r.text
        assert r.json()["kwargs"] == {"token_id": "abc"}
        assert r.json()["module"] == "users"
        assert call("GET", f"/dead-letters/{uuid.uuid4()}").status_code == 404

    def test_the_badge_counts_open_letters_only(self, call: Call, db: Db) -> None:
        assert call("GET", "/dead-letters/badge").json() == {
            "count": 0,
            "tone": "neutral",
        }
        insert_dead_letter(db)
        insert_dead_letter(db)
        insert_dead_letter(db, status="replayed")
        insert_dead_letter(db, status="discarded")

        r = call("GET", "/dead-letters/badge")

        assert r.json() == {"count": 2, "tone": "destructive"}

    def test_a_message_shows_every_attempt_and_its_dead_letter(
        self, call: Call, db: Db
    ) -> None:
        letter = insert_dead_letter(db)
        task_id = str(db.one("SELECT task_id FROM dead_letters")["task_id"])
        insert_job_run(db, task_id=task_id, status="retrying", started="-3 minutes")
        insert_job_run(
            db, task_id=task_id, status="failed", attempt=2, started="-1 minute"
        )
        insert_job_run(db, status="succeeded")

        r = call("GET", f"/messages/{task_id}")

        assert r.status_code == 200, r.text
        assert [run["attempt"] for run in r.json()["runs"]] == [1, 2]
        assert r.json()["dead_letter"]["id"] == letter

    def test_a_dead_letter_list_answers_without_runs_or_letters(
        self, call: Call
    ) -> None:
        r = call("GET", "/dead-letters")

        assert r.json() == {"items": [], "next_cursor": None}
