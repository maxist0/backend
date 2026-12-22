"""Runtime log levels through the admin API: Redis, the audit event, the errors.

The caller is an `admin` with a fresh step-up; who may call is tested in
`test_access.py`.
"""

import logging

import pytest
import redis.asyncio as redis
from fastapi.testclient import TestClient
from httpx2 import Response

from tests.helpers import (
    Db,
    assert_problem,
    assert_replayed,
    keyed,
    new_idempotency_key,
    stored_log_levels,
)
from tests.integration.modules.config.conftest import (
    REASON,
    REASON_TEXT,
    Call,
    change_events,
    wait_until,
)

EVENT = "core.log_level_changed"


def _set(call: Call, target: str, level: str = "DEBUG", **body: object) -> Response:
    return call(
        "PUT",
        f"/log-levels/{target}",
        json={"level": level, "ttl_seconds": 600, "reason": REASON, **body},
    )


async def _unreachable(*_args: object, **_kwargs: object) -> object:
    raise redis.ConnectionError("probe")


class TestSet:
    def test_sets_the_level_in_redis_and_answers_the_target(
        self, client: TestClient, call: Call
    ) -> None:
        r = call(
            "PUT",
            "/log-levels/notes",
            json={"level": "DEBUG", "ttl_seconds": 600, "reason": REASON},
        )

        assert r.status_code == 200, r.text
        body = r.json()
        assert body["target"] == "notes"
        assert body["override"]["level"] == "DEBUG"
        assert 590 <= body["override"]["ttl_seconds"] <= 600
        assert (body["effective_level"], body["source"]) == ("DEBUG", "override")
        overrides, _ = stored_log_levels()
        assert overrides["notes"][0] == "DEBUG"
        assert wait_until(
            client,
            lambda: logging.getLogger("app.modules.notes").level == logging.DEBUG,
        )

    def test_records_the_reason_and_the_admin(self, call: Call, db: Db) -> None:
        call(
            "PUT",
            "/log-levels/core.outbox",
            json={"level": "WARNING", "ttl_seconds": 60, "reason": REASON},
        )

        [event] = change_events(db, EVENT)
        assert event["actor_type"] == "admin"
        assert event["details"] == {
            "target": "core.outbox",
            "old_level": None,
            "new_level": "WARNING",
            "ttl_seconds": 60,
            "reason_category": "incident",
        }
        assert event["reason"] == REASON_TEXT
        assert event["ip_address"] == "testclient"

    def test_a_core_area_inherits_the_level_of_core(self, call: Call) -> None:
        call(
            "PUT",
            "/log-levels/core",
            json={"level": "ERROR", "ttl_seconds": 60, "reason": REASON},
        )

        body = call("GET", "/modules").json()
        targets = {t["target"]: t for t in body["core_log_targets"]}
        assert targets["core"]["source"] == "override"
        assert targets["core.outbox"]["override"] is None
        assert targets["core.outbox"]["effective_level"] == "ERROR"
        assert targets["core.outbox"]["source"] == "core"

    def test_a_retry_with_the_same_key_is_replayed(self, call: Call, db: Db) -> None:
        key = new_idempotency_key()
        body = {"level": "INFO", "ttl_seconds": 60, "reason": REASON}

        first = call("PUT", "/log-levels/audit", json=body, headers=keyed(key))
        retry = call("PUT", "/log-levels/audit", json=body, headers=keyed(key))

        assert first.status_code == 200, first.text
        assert_replayed(first, retry)
        assert len(change_events(db, EVENT)) == 1

    def test_an_unknown_target_is_404(self, call: Call, db: Db) -> None:
        r = call(
            "PUT",
            "/log-levels/taskiq",
            json={"level": "DEBUG", "ttl_seconds": 60, "reason": REASON},
        )

        assert_problem(r, 404, "log_target_not_found")
        assert stored_log_levels()[0] == {}
        assert change_events(db, EVENT) == []

    @pytest.mark.parametrize(
        "body",
        [
            {"level": "DEBUG", "ttl_seconds": 3601, "reason": REASON},
            {"level": "DEBUG", "ttl_seconds": 0, "reason": REASON},
            {"level": "DEBUG", "ttl_seconds": "60", "reason": REASON},
            {"level": "debug", "ttl_seconds": 60, "reason": REASON},
            {"level": "CRITICAL", "ttl_seconds": 60, "reason": REASON},
            {"level": "DEBUG", "ttl_seconds": 60},
            {"level": "DEBUG", "ttl_seconds": 60, "reason": {"category": "incident"}},
            {
                "level": "DEBUG",
                "ttl_seconds": 60,
                "reason": {"category": "incident", "text": "  ab  "},
            },
            {
                "level": "DEBUG",
                "ttl_seconds": 60,
                "reason": {"category": "incident", "text": "x" * 501},
            },
            {
                "level": "DEBUG",
                "ttl_seconds": 60,
                "reason": {"category": "curiosity", "text": "just looking"},
            },
            {"level": "DEBUG", "ttl_seconds": 60, "reason": REASON, "actor": "x"},
        ],
    )
    def test_an_invalid_body_is_422(
        self, call: Call, db: Db, body: dict[str, object]
    ) -> None:
        assert_problem(
            call("PUT", "/log-levels/notes", json=body), 422, "validation_error"
        )
        assert change_events(db, EVENT) == []

    def test_redis_unreachable_is_503_and_changes_nothing(
        self, call: Call, db: Db, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            "app.modules.config.service.log_levels.set_log_level", _unreachable
        )

        r = _set(call, "notes")

        assert_problem(r, 503, "log_levels_unavailable")
        assert "probe" not in r.text
        assert change_events(db, EVENT) == []


class TestReset:
    def test_removes_the_override_and_records_the_reason(
        self, call: Call, db: Db
    ) -> None:
        _set(call, "notes")

        r = call(
            "POST",
            "/log-levels/notes/reset",
            json={"reason": {"category": "debugging", "text": "done looking"}},
        )

        assert r.status_code == 200, r.text
        assert r.json()["override"] is None
        assert r.json()["source"] == "default"
        assert "notes" not in stored_log_levels()[0]
        reset = change_events(db, EVENT)[-1]
        assert reset["details"]["new_level"] is None  # ty: ignore[not-subscriptable]  # a JSONB dict
        assert reset["details"]["reason_category"] == "debugging"  # ty: ignore[not-subscriptable]  # a JSONB dict
        assert reset["reason"] == "done looking"

    def test_without_an_override_is_409_and_records_nothing(
        self, call: Call, db: Db
    ) -> None:
        key = new_idempotency_key()

        r = call(
            "POST",
            "/log-levels/notes/reset",
            json={"reason": REASON},
            headers=keyed(key),
        )

        assert_problem(r, 409, "log_level_already_default")
        assert change_events(db, EVENT) == []

    def test_an_unknown_target_is_404(self, call: Call) -> None:
        r = call("POST", "/log-levels/core.nothing/reset", json={"reason": REASON})

        assert_problem(r, 404, "log_target_not_found")
