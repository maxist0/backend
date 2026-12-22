"""Feature flags and their overrides through the admin API."""

import uuid

import pytest
from fastapi.testclient import TestClient

from app.core import flag_enabled
from tests.helpers import Db, assert_problem, keyed, new_idempotency_key
from tests.integration.modules.config.conftest import (
    REASON,
    REASON_TEXT,
    Call,
    change_events,
    wait_until,
)

FLAG_EVENT = "core.flag_changed"
OVERRIDE_EVENT = "core.flag_override_changed"
RESET = {"reason": REASON}


def _override_path(subject_id: uuid.UUID, subject_type: str = "user") -> str:
    return f"/flags/notes.pinning/overrides/{subject_type}/{subject_id}"


class TestList:
    def test_lists_the_declared_flags_without_kill_switches(self, call: Call) -> None:
        r = call("GET", "/flags")

        assert r.status_code == 200, r.text
        assert r.json()["items"] == [
            {
                "name": "notes.beta",
                "module": "notes",
                "description": "Beta",
                "public": False,
                "default": True,
                "enabled": True,
                "rollout_percent": None,
                "switched": False,
                "override_count": 0,
                "updated_at": None,
            },
            {
                "name": "notes.pinning",
                "module": "notes",
                "description": "Pin notes",
                "public": True,
                "default": False,
                "enabled": False,
                "rollout_percent": None,
                "switched": False,
                "override_count": 0,
                "updated_at": None,
            },
        ]

    def test_shows_the_switched_value_and_the_override_count(self, call: Call) -> None:
        call("PUT", "/flags/notes.pinning", json={"enabled": True, "reason": REASON})
        call(
            "PUT",
            _override_path(uuid.uuid4()),
            json={"enabled": False, "reason": REASON},
        )

        items = {item["name"]: item for item in call("GET", "/flags").json()["items"]}

        assert items["notes.pinning"]["enabled"] is True
        assert items["notes.pinning"]["switched"] is True
        assert items["notes.pinning"]["override_count"] == 1


class TestSwitch:
    def test_switches_with_a_rollout_and_records_the_reason(
        self, client: TestClient, call: Call, db: Db
    ) -> None:
        r = call(
            "PUT",
            "/flags/notes.pinning",
            json={"enabled": True, "rollout_percent": 25, "reason": REASON},
        )

        assert r.status_code == 200, r.text
        assert r.json()["enabled"] is True
        assert r.json()["rollout_percent"] == 25
        assert r.json()["switched"] is True
        [event] = change_events(db, FLAG_EVENT)
        assert event["details"] == {
            "flag": "notes.pinning",
            "old_enabled": None,
            "old_rollout_percent": None,
            "new_enabled": True,
            "new_rollout_percent": 25,
            "reason_category": "incident",
        }
        assert event["reason"] == REASON_TEXT
        assert wait_until(client, lambda: flag_enabled("notes.pinning"))

    @pytest.mark.parametrize("name", ["notes.unknown", "module.notes.enabled"])
    def test_an_undeclared_flag_or_a_kill_switch_is_404(
        self, call: Call, db: Db, name: str
    ) -> None:
        r = call("PUT", f"/flags/{name}", json={"enabled": False, "reason": REASON})

        assert_problem(r, 404, "flag_not_found")
        assert db.scalar("SELECT count(*) FROM runtime_flags") == 0

    @pytest.mark.parametrize(
        "body",
        [
            {"enabled": True, "rollout_percent": 101, "reason": REASON},
            {"enabled": True, "rollout_percent": -1, "reason": REASON},
            {"enabled": "yes", "reason": REASON},
            {"enabled": True},
        ],
    )
    def test_an_invalid_body_is_422(self, call: Call, body: dict[str, object]) -> None:
        r = call("PUT", "/flags/notes.pinning", json=body)

        assert_problem(r, 422, "validation_error")


class TestReset:
    def test_returns_the_flag_to_its_default(self, call: Call, db: Db) -> None:
        call("PUT", "/flags/notes.beta", json={"enabled": False, "reason": REASON})

        r = call("POST", "/flags/notes.beta/reset", json=RESET)

        assert r.status_code == 200, r.text
        assert (r.json()["enabled"], r.json()["switched"]) == (True, False)
        assert db.scalar("SELECT count(*) FROM runtime_flags") == 0
        assert change_events(db, FLAG_EVENT)[-1]["details"]["new_enabled"] is None  # ty: ignore[not-subscriptable]  # a JSONB dict

    def test_a_flag_not_switched_is_409(self, call: Call, db: Db) -> None:
        r = call(
            "POST",
            "/flags/notes.beta/reset",
            json=RESET,
            headers=keyed(new_idempotency_key()),
        )

        assert_problem(r, 409, "flag_already_default")
        assert change_events(db, FLAG_EVENT) == []


class TestOverrides:
    def test_set_list_and_reset_an_override(self, call: Call, db: Db) -> None:
        user = uuid.uuid4()

        r = call("PUT", _override_path(user), json={"enabled": True, "reason": REASON})

        assert r.status_code == 200, r.text
        assert r.json()["subject_type"] == "user"
        assert r.json()["subject_id"] == str(user)
        assert r.json()["enabled"] is True
        page = call("GET", "/flags/notes.pinning/overrides").json()
        assert [item["subject_id"] for item in page["items"]] == [str(user)]
        assert page["next_cursor"] is None

        reset = call("POST", f"{_override_path(user)}/reset", json=RESET)

        assert reset.status_code == 204
        assert reset.content == b""
        assert db.scalar("SELECT count(*) FROM runtime_flag_overrides") == 0
        events = change_events(db, OVERRIDE_EVENT)
        assert [(e["details"]["old"], e["details"]["new"]) for e in events] == [  # ty: ignore[not-subscriptable]  # a JSONB dict
            (None, True),
            (True, None),
        ]
        assert all(e["reason"] == REASON_TEXT for e in events)

    def test_pages_and_filters_by_subject_type(self, call: Call) -> None:
        for subject_type in ("user", "user", "org"):
            call(
                "PUT",
                _override_path(uuid.uuid4(), subject_type),
                json={"enabled": True, "reason": REASON},
            )

        first = call("GET", "/flags/notes.pinning/overrides", params={"limit": 2})
        rest = call(
            "GET",
            "/flags/notes.pinning/overrides",
            params={"limit": 2, "cursor": first.json()["next_cursor"]},
        )
        orgs = call(
            "GET", "/flags/notes.pinning/overrides", params={"subject_type": "org"}
        )

        assert len(first.json()["items"]) == 2
        assert len(rest.json()["items"]) == 1
        assert rest.json()["next_cursor"] is None
        assert [item["subject_type"] for item in orgs.json()["items"]] == ["org"]

    def test_resetting_a_missing_override_is_404(self, call: Call) -> None:
        r = call("POST", f"{_override_path(uuid.uuid4())}/reset", json=RESET)

        assert_problem(r, 404, "flag_override_not_found")

    def test_a_kill_switch_takes_no_override(self, call: Call) -> None:
        r = call(
            "PUT",
            f"/flags/module.notes.enabled/overrides/user/{uuid.uuid4()}",
            json={"enabled": False, "reason": REASON},
        )

        assert_problem(r, 404, "flag_not_found")

    def test_an_unknown_flag_has_no_overrides(self, call: Call) -> None:
        assert_problem(
            call("GET", "/flags/notes.unknown/overrides"), 404, "flag_not_found"
        )

    @pytest.mark.parametrize(
        "path", ["team/0193e4a0-0000-7000-8000-000000000001", "user/not-a-uuid"]
    )
    def test_an_invalid_subject_is_422(self, call: Call, path: str) -> None:
        r = call(
            "PUT",
            f"/flags/notes.pinning/overrides/{path}",
            json={"enabled": True, "reason": REASON},
        )

        assert_problem(r, 422, "validation_error")
