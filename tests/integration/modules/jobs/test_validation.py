"""Malformed and oversized input to the jobs admin routes is a 422 at the right field.

The caller is an `admin` with a fresh step-up, so the 422 is the route's own
answer and nothing is written.
"""

import uuid
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.core.pagination import MAX_PAGE_SIZE
from tests.helpers import Db, assert_problem
from tests.integration.modules.jobs.conftest import REASON, Staff, StaffFactory, caller

CLEANUP = "users.cleanup"
SOME_ID = uuid.UUID("0193e4a0-0000-7000-8000-00000000dead")
WRITES: list[tuple[str, dict[str, Any]]] = [
    (f"/dead-letters/{SOME_ID}/replay", {"reason": REASON}),
    (f"/dead-letters/{SOME_ID}/discard", {"reason": REASON}),
    ("/dead-letters/replay", {"task_name": CLEANUP, "reason": REASON}),
    (f"/schedules/{CLEANUP}/pause", {"reason": REASON}),
    (f"/schedules/{CLEANUP}/resume", {"reason": REASON}),
    (f"/schedules/{CLEANUP}/run", {"reason": REASON}),
]


@pytest.fixture
def admin(client: TestClient, staff: StaffFactory) -> Staff:
    return staff(client, "root", "admin")


def _first_error(r: Any) -> dict[str, str]:  # noqa: ANN401 - an httpx response
    error: dict[str, str] = r.json()["errors"][0]
    return error


def _nothing_written(db: Db) -> None:
    for table in ("job_dispatches", "job_pauses"):
        assert db.scalar(f"SELECT count(*) FROM {table}") == 0
    assert (
        db.scalar("SELECT count(*) FROM audit_events WHERE event_type LIKE 'jobs.%'")
        == 0
    )


@pytest.mark.parametrize(
    ("path", "body"),
    WRITES,
    ids=lambda v: v[:40] if isinstance(v, str) else "body",
)
class TestWriteBodies:
    def test_an_unknown_field_is_rejected(
        self, client: TestClient, db: Db, admin: Staff, path: str, body: dict[str, Any]
    ) -> None:
        """Mass assignment: nothing the model does not declare is accepted."""
        r = caller(client, admin)("POST", path, json={**body, "actor_id": "x"})

        assert_problem(r, 422, "validation_error")
        assert _first_error(r)["field"] == "actor_id"
        _nothing_written(db)

    def test_a_missing_reason_is_rejected(
        self, client: TestClient, db: Db, admin: Staff, path: str, body: dict[str, Any]
    ) -> None:
        without = {key: value for key, value in body.items() if key != "reason"}

        r = caller(client, admin)("POST", path, json=without)

        assert_problem(r, 422, "validation_error")
        assert _first_error(r)["field"] == "reason"
        _nothing_written(db)

    @pytest.mark.parametrize(
        "reason",
        [
            {"category": "incident", "text": "x"},
            {"category": "incident", "text": "  "},
            {"category": "incident", "text": "y" * 10_000},
            {"category": "no-such-category", "text": "a good reason"},
            {"category": "incident", "text": "ok text", "extra": 1},
            "because",
        ],
        ids=["short", "blank", "huge", "category", "extra", "string"],
    )
    def test_a_bad_reason_is_rejected(
        self,
        client: TestClient,
        db: Db,
        admin: Staff,
        path: str,
        body: dict[str, Any],
        reason: object,
    ) -> None:
        r = caller(client, admin)("POST", path, json={**body, "reason": reason})

        assert_problem(r, 422, "validation_error")
        assert _first_error(r)["field"].startswith("reason")
        _nothing_written(db)

    def test_a_body_that_is_not_json_is_rejected(
        self,
        client: TestClient,
        admin: Staff,
        path: str,
        body: dict[str, Any],  # noqa: ARG002 - the class parametrizes path and body together
    ) -> None:
        r = caller(client, admin)(
            "POST",
            path,
            content=b"{not json",
            headers={"Content-Type": "application/json"},
        )

        assert r.status_code == 422, r.text


class TestPathAndQuery:
    def test_a_dead_letter_id_must_be_a_uuid(
        self, client: TestClient, admin: Staff
    ) -> None:
        r = caller(client, admin)("GET", "/dead-letters/not-a-uuid")

        assert_problem(r, 422, "validation_error")
        assert _first_error(r)["field"] == "path.dead_letter_id"

    def test_a_task_id_is_bounded(self, client: TestClient, admin: Staff) -> None:
        r = caller(client, admin)("GET", f"/messages/{'a' * 65}")

        assert_problem(r, 422, "validation_error")

    def test_a_task_name_is_bounded(self, client: TestClient, admin: Staff) -> None:
        r = caller(client, admin)(
            "POST",
            f"/schedules/{'t' * 201}/run",
            json={"reason": REASON},
        )

        assert_problem(r, 422, "validation_error")

    @pytest.mark.parametrize(
        ("path", "params", "field"),
        [
            ("/runs", {"status": "bogus"}, "query.status"),
            ("/runs", {"task_name": "t" * 201}, "query.task_name"),
            ("/runs", {"task_name": ""}, "query.task_name"),
            ("/runs", {"from": "yesterday"}, "query.from"),
            ("/runs", {"from": "2026-12-22T10:00:00"}, "query.from"),
            ("/runs", {"cursor": "garbage"}, "query.cursor"),
            ("/dead-letters", {"status": "bogus"}, "query.status"),
            ("/dead-letters", {"reason": "bogus"}, "query.reason"),
            ("/dead-letters", {"task_name": "t" * 201}, "query.task_name"),
            ("/dead-letters", {"cursor": "garbage"}, "query.cursor"),
        ],
        ids=str,
    )
    def test_a_bad_filter_is_rejected(
        self,
        client: TestClient,
        admin: Staff,
        path: str,
        params: dict[str, str],
        field: str,
    ) -> None:
        r = caller(client, admin)("GET", path, params=params)

        assert_problem(r, 422, "validation_error")
        assert _first_error(r)["field"] == field

    def test_an_empty_time_range_is_rejected(
        self, client: TestClient, admin: Staff
    ) -> None:
        r = caller(client, admin)(
            "GET",
            "/runs",
            params={"from": "2026-12-22T10:00:00Z", "to": "2026-12-22T10:00:00Z"},
        )

        assert_problem(r, 422, "validation_error")
        assert _first_error(r)["field"] == "query.to"

    @pytest.mark.parametrize("path", ["/runs", "/dead-letters"])
    @pytest.mark.parametrize("limit", [0, -1, MAX_PAGE_SIZE + 1])
    def test_a_page_size_out_of_range_is_rejected(
        self, client: TestClient, admin: Staff, path: str, limit: int
    ) -> None:
        r = caller(client, admin)("GET", path, params={"limit": limit})

        assert_problem(r, 422, "validation_error")
        assert _first_error(r)["field"] == "query.limit"


class TestPauseRequest:
    def _pause(self, client: TestClient, admin: Staff, until: object) -> Any:  # noqa: ANN401 - an httpx response
        return caller(client, admin)(
            "POST",
            f"/schedules/{CLEANUP}/pause",
            json={"until": until, "reason": REASON},
        )

    @pytest.mark.parametrize(
        ("until", "why"),
        [
            (timedelta(minutes=-1), "past"),
            (timedelta(days=366), "beyond a year"),
        ],
        ids=str,
    )
    def test_an_end_out_of_range_is_rejected(
        self, client: TestClient, db: Db, admin: Staff, until: timedelta, why: str
    ) -> None:
        r = self._pause(client, admin, (datetime.now(UTC) + until).isoformat())

        assert_problem(r, 422, "validation_error")
        assert _first_error(r)["field"] == "until"
        assert why
        _nothing_written(db)

    @pytest.mark.parametrize(
        "until",
        ["2099-01-01T00:00:00", "tomorrow", 12345],
        ids=["naive", "word", "int"],
    )
    def test_an_end_without_an_offset_or_not_a_time_is_rejected(
        self, client: TestClient, db: Db, admin: Staff, until: object
    ) -> None:
        r = self._pause(client, admin, until)

        assert_problem(r, 422, "validation_error")
        _nothing_written(db)

    def test_an_end_in_range_with_an_offset_is_accepted(
        self, client: TestClient, db: Db, admin: Staff
    ) -> None:
        until = (datetime.now(UTC) + timedelta(days=3)).astimezone(
            timezone(timedelta(hours=2))
        )

        r = self._pause(client, admin, until.isoformat())

        assert r.status_code == 200, r.text
        stored = db.scalar("SELECT until FROM job_pauses")
        assert abs((stored - until).total_seconds()) < 1
