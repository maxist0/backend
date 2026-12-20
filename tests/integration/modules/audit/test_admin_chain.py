"""The chain status and its verification: `/chain`, `/chain/days`, `/verifications`.

Past days are built with `audit_seal_at` as the owner (`seal_at`); a
tampered row is changed as the owner, like an attacker with database access.
"""

from datetime import UTC, date, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from httpx2 import Response

from tests.helpers import (
    Db,
    assert_problem,
    assert_rate_limited,
    assert_replayed,
    audit_events,
    bearer,
    db_clock,
    keyed,
    new_idempotency_key,
)
from tests.integration.modules.audit.conftest import (
    CHAIN,
    EVENTS,
    VERIFICATIONS,
    Staff,
    StaffFactory,
    insert_event,
    seal_at,
)

DAY_1 = date(2020, 3, 1)
DAY_2 = DAY_1 + timedelta(days=1)
DAY_3 = DAY_1 + timedelta(days=2)
DAYS = f"{CHAIN}/days"


def _verify(
    client: TestClient,
    who: Staff,
    first: date = DAY_1,
    last: date = DAY_3,
    headers: dict[str, str] | None = None,
    **extra: object,
) -> Response:
    return client.post(
        VERIFICATIONS,
        json={"from": first.isoformat(), "to": last.isoformat(), **extra},
        headers={**bearer(who.token), **(headers or {})},
    )


def _days(client: TestClient, who: Staff, **params: Any) -> Response:  # noqa: ANN401 - query values of any type
    return client.get(DAYS, params=params, headers=bearer(who.token))


def _history(db: Db) -> list[str]:
    """Day 1 with three events, day 2 empty, day 3 with two (not closed)."""
    day_1 = [insert_event(db, "probe.happened") for _ in range(3)]
    seal_at(db, DAY_1)
    day_3 = [insert_event(db, "probe.happened") for _ in range(2)]
    seal_at(db, DAY_3)
    return [*day_1, *day_3]


def _tamper(db: Db, day: date = DAY_1, seq: int = 2) -> None:
    db.execute(
        "UPDATE audit_events SET details = '{\"n\": 99}' WHERE chain = :d AND seq = :s",
        d=day,
        s=seq,
    )


@pytest.fixture
def admin(staff: StaffFactory) -> Staff:
    return staff("root", "admin")


@pytest.fixture
def support(staff: StaffFactory) -> Staff:
    return staff("helper", "support")


class TestStatus:
    def test_the_status_of_an_unsealed_trail(
        self, client: TestClient, support: Staff
    ) -> None:
        r = client.get(CHAIN, headers=bearer(support.token))

        assert r.status_code == 200, r.text
        body = r.json()
        assert body["open"]["chain"] is None
        assert body["open"]["last_seq"] == 0
        # Registering the staff member wrote events nobody sealed.
        assert body["open"]["unsealed"] > 0
        assert body["open"]["oldest_unsealed_age_seconds"] >= 0
        assert body["last_verification"] is None
        assert body["retention_days"] == 365

    def test_the_open_chain_and_the_last_verification(
        self, client: TestClient, db: Db, admin: Staff
    ) -> None:
        _history(db)
        made = _verify(client, admin).json()

        body = client.get(CHAIN, headers=bearer(admin.token)).json()

        assert body["open"]["chain"] == DAY_3.isoformat()
        assert body["open"]["last_seq"] == 2
        # Only the verification event waits for the sealer.
        assert body["open"]["unsealed"] == 1
        assert body["last_verification"] == {
            "event_id": made["event_id"],
            "occurred_at": body["last_verification"]["occurred_at"],
            "actor_type": "admin",
            "first": DAY_1.isoformat(),
            "last": DAY_3.isoformat(),
            "problems": 0,
            "first_problem": None,
        }


class TestVerify:
    def test_a_clean_chain_is_ok_and_the_check_is_an_audit_event(
        self, client: TestClient, db: Db, admin: Staff
    ) -> None:
        _history(db)

        r = _verify(client, admin)

        assert r.status_code == 201, r.text
        body = r.json()
        assert {k: v for k, v in body.items() if k != "event_id"} == {
            "first": DAY_1.isoformat(),
            "last": DAY_3.isoformat(),
            "ok": True,
            "problems": [],
        }
        row = db.one(
            "SELECT event_type, actor_type, actor_pseudonym, details FROM audit_events "
            "WHERE id = CAST(:i AS uuid)",
            i=body["event_id"],
        )
        assert (row["event_type"], row["actor_type"]) == (
            "core.chain_verified",
            "admin",
        )
        assert row["actor_pseudonym"] is not None
        assert row["details"] == {
            "first": "2020-03-01",
            "last": "2020-03-03",
            "problems": 0,
            "first_problem": None,
            "problem_days": "",
        }

    def test_a_changed_row_is_a_hash_mismatch(
        self, client: TestClient, db: Db, admin: Staff
    ) -> None:
        _history(db)
        changed = db.scalar(
            "SELECT id FROM audit_events WHERE chain = :d AND seq = 2", d=DAY_1
        )
        _tamper(db)

        r = _verify(client, admin)
        detail = client.get(f"{EVENTS}/{changed}", headers=bearer(admin.token))

        assert r.status_code == 201, r.text
        assert r.json()["ok"] is False
        assert r.json()["problems"] == [
            {"chain": "2020-03-01", "seq": 2, "problem": "hash_mismatch"}
        ]
        assert detail.json()["integrity"] == "mismatch"
        details = audit_events(db, "core.chain_verified")[0]["details"]
        assert details["problems"] == 1
        assert details["first_problem"] == "2020-03-01#2 hash_mismatch"
        failures = client.get(
            EVENTS,
            params={"outcome": "failure", "event_type": "core.chain_verified"},
            headers=bearer(admin.token),
        )
        assert [item["id"] for item in failures.json()["items"]] == [
            r.json()["event_id"]
        ]

    def test_support_may_not_verify(
        self, client: TestClient, db: Db, support: Staff
    ) -> None:
        assert_problem(_verify(client, support), 403, "permission_denied")
        assert audit_events(db, "core.chain_verified") == []

    @pytest.mark.parametrize(
        ("body", "field"),
        [
            ({"from": "2020-03-03", "to": "2020-03-01"}, "to"),
            ({"from": "2019-01-01", "to": "2020-01-02"}, "to"),
            ({"from": "2020-03-01", "to": "2999-01-01"}, "to"),
            ({"from": "2020-03-01", "to": "2020-03-01", "extra": 1}, "extra"),
            ({"to": "2020-03-01"}, "from"),
        ],
        ids=["reversed", "too-long", "future", "extra", "missing"],
    )
    def test_a_bad_range_is_a_422(
        self, client: TestClient, admin: Staff, body: dict[str, object], field: str
    ) -> None:
        r = client.post(VERIFICATIONS, json=body, headers=bearer(admin.token))

        assert_problem(r, 422, "validation_error")
        assert r.json()["errors"][0]["field"] == field

    def test_without_a_token_it_is_a_401(self, client: TestClient) -> None:
        r = client.post(VERIFICATIONS, json={"from": "2020-03-01", "to": "2020-03-01"})

        assert_problem(r, 401, "unauthorized")

    def test_a_retry_replays_the_answer_and_verifies_once(
        self, client: TestClient, db: Db, admin: Staff
    ) -> None:
        _history(db)
        key = new_idempotency_key()

        first = _verify(client, admin, headers=keyed(key))
        retry = _verify(client, admin, headers=keyed(key))

        assert first.status_code == 201, first.text
        assert_replayed(first, retry)
        assert len(audit_events(db, "core.chain_verified")) == 1

    def test_it_is_rate_limited_per_admin(
        self, client: TestClient, admin: Staff, staff: StaffFactory
    ) -> None:
        """6 a minute; the 7th is a 429."""
        other = staff("other", "admin")
        statuses = {_verify(client, admin, DAY_1, DAY_1).status_code for _ in range(6)}

        r = _verify(client, admin, DAY_1, DAY_1)

        assert statuses == {201}
        assert_rate_limited(r, window=60)
        assert _verify(client, other, DAY_1, DAY_1).status_code == 201


class TestDays:
    def test_days_without_a_verification_are_unchecked(
        self, client: TestClient, db: Db, support: Staff
    ) -> None:
        _history(db)

        r = _days(
            client, support, **{"from": DAY_1.isoformat(), "to": DAY_3.isoformat()}
        )

        assert r.status_code == 200, r.text
        day_1_rows = db.scalar(
            "SELECT count(*) FROM audit_events WHERE chain = :d", d=DAY_1
        )
        assert [
            (d["day"], d["last_seq"], d["status"], d["problems"])
            for d in r.json()["days"]
        ] == [
            ("2020-03-01", day_1_rows, "unchecked", 0),
            ("2020-03-02", 0, "unchecked", 0),
            ("2020-03-03", None, "unchecked", 0),
        ]
        assert r.json()["days"][0]["closed_at"] is not None

    def test_the_newest_verification_covering_a_day_decides(
        self, client: TestClient, db: Db, admin: Staff
    ) -> None:
        _history(db)
        _verify(client, admin)
        _tamper(db)
        _verify(client, admin, DAY_1, DAY_1)

        r = _days(client, admin, **{"from": DAY_1.isoformat(), "to": DAY_3.isoformat()})

        assert [(d["day"], d["status"], d["problems"]) for d in r.json()["days"]] == [
            ("2020-03-01", "broken", 1),
            ("2020-03-02", "ok", 0),
            ("2020-03-03", "ok", 0),
        ]

    def test_today_is_open_and_later_days_are_left_out(
        self, client: TestClient, db: Db, support: Staff
    ) -> None:
        today = db_clock(db).astimezone(UTC).date()

        r = _days(
            client,
            support,
            **{
                "from": (today - timedelta(days=1)).isoformat(),
                "to": (today + timedelta(days=3)).isoformat(),
            },
        )

        assert [(d["day"], d["status"]) for d in r.json()["days"]] == [
            ((today - timedelta(days=1)).isoformat(), "unchecked"),
            (today.isoformat(), "open"),
        ]

    def test_the_default_is_the_last_365_days(
        self, client: TestClient, support: Staff
    ) -> None:
        days = _days(client, support).json()["days"]

        assert len(days) == 365
        assert days[-1]["status"] == "open"

    @pytest.mark.parametrize(
        "params",
        [
            {"from": "2020-03-03", "to": "2020-03-01"},
            {"from": "2019-01-01", "to": "2020-01-02"},
            {"from": "not-a-date"},
        ],
        ids=["reversed", "too-long", "malformed"],
    )
    def test_a_bad_range_is_a_422(
        self, client: TestClient, support: Staff, params: dict[str, str]
    ) -> None:
        assert_problem(_days(client, support, **params), 422, "validation_error")
