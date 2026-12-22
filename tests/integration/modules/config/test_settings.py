"""Runtime settings through the admin API."""

import pytest
from fastapi.testclient import TestClient

from app.core import runtime_setting
from tests.helpers import Db, assert_problem
from tests.integration.modules.config.conftest import (
    REASON,
    REASON_TEXT,
    Call,
    change_events,
    wait_until,
)

EVENT = "core.setting_changed"
RESET = {"reason": REASON}


class TestList:
    def test_lists_every_setting_with_its_rules(self, call: Call) -> None:
        r = call("GET", "/settings")

        assert r.status_code == 200, r.text
        items = {item["name"]: item for item in r.json()["items"]}
        assert list(items) == sorted(items)
        assert items["notes.max_length"] == {
            "name": "notes.max_length",
            "module": "notes",
            "description": "Longest note",
            "public": False,
            "type": "int",
            "default": 500,
            "code_default": 500,
            "env_default": None,
            "value": 500,
            "source": "code",
            "changed": False,
            "minimum": 1,
            "maximum": 10_000,
            "choices": [],
            "updated_at": None,
        }
        assert items["notes.mode"]["choices"] == ["plain", "rich"]
        assert items["notes.ratio"]["type"] == "float"
        assert items["notes.archive"]["type"] == "bool"


class TestChange:
    def test_changes_the_value_everywhere_and_records_the_reason(
        self, client: TestClient, call: Call, db: Db
    ) -> None:
        r = call(
            "PUT", "/settings/notes.max_length", json={"value": 42, "reason": REASON}
        )

        assert r.status_code == 200, r.text
        assert (r.json()["value"], r.json()["changed"]) == (42, True)
        assert r.json()["source"] == "admin"
        assert r.json()["updated_at"] is not None
        [event] = change_events(db, EVENT)
        assert event["details"] == {
            "setting": "notes.max_length",
            "old": None,
            "new": 42,
            "reason_category": "incident",
        }
        assert event["reason"] == REASON_TEXT
        assert wait_until(
            client, lambda: runtime_setting("notes.max_length", int) == 42
        )

    @pytest.mark.parametrize(
        ("name", "value", "stored"),
        [
            ("notes.ratio", 2, 2.0),
            ("notes.ratio", 0.25, 0.25),
            ("notes.mode", "rich", "rich"),
            ("notes.archive", True, True),
        ],
    )
    def test_each_type_is_accepted(
        self, call: Call, name: str, value: object, stored: object
    ) -> None:
        r = call("PUT", f"/settings/{name}", json={"value": value, "reason": REASON})

        assert r.status_code == 200, r.text
        assert r.json()["value"] == stored

    @pytest.mark.parametrize(
        ("name", "value"),
        [
            ("notes.max_length", 0),
            ("notes.max_length", 10_001),
            ("notes.max_length", "42"),
            ("notes.max_length", True),
            ("notes.max_length", 1.5),
            ("notes.mode", "html"),
            ("notes.archive", 1),
        ],
    )
    def test_a_value_the_declaration_refuses_is_400(
        self, call: Call, db: Db, name: str, value: object
    ) -> None:
        r = call("PUT", f"/settings/{name}", json={"value": value, "reason": REASON})

        assert_problem(r, 400, "invalid_setting_value")
        assert name in r.json()["detail"]
        assert db.scalar("SELECT count(*) FROM runtime_settings") == 0
        assert change_events(db, EVENT) == []

    def test_an_undeclared_setting_is_404(self, call: Call) -> None:
        r = call("PUT", "/settings/notes.nothing", json={"value": 1, "reason": REASON})

        assert_problem(r, 404, "setting_not_found")

    @pytest.mark.parametrize(
        "body",
        [
            {"reason": REASON},
            {"value": None, "reason": REASON},
            {"value": [1], "reason": REASON},
            {"value": "x" * 1001, "reason": REASON},
            {"value": 1},
        ],
    )
    def test_an_invalid_body_is_422(self, call: Call, body: dict[str, object]) -> None:
        r = call("PUT", "/settings/notes.mode", json=body)

        assert_problem(r, 422, "validation_error")


@pytest.fixture
def length_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """`RUNTIME_NOTES_MAX_LENGTH=600`, read when the app starts."""
    monkeypatch.setenv("RUNTIME_NOTES_MAX_LENGTH", "600")


@pytest.mark.usefixtures("length_from_env")
class TestEnvironmentDefault:
    """Code default < `RUNTIME_*` variable < admin (ADR 0029)."""

    def test_the_variable_replaces_the_code_default(
        self, client: TestClient, call: Call
    ) -> None:
        r = call("GET", "/settings")

        item = {i["name"]: i for i in r.json()["items"]}["notes.max_length"]
        assert {k: item[k] for k in ("default", "code_default", "env_default")} == {
            "default": 600,
            "code_default": 500,
            "env_default": 600,
        }
        assert (item["value"], item["source"], item["changed"]) == (600, "env", False)
        assert wait_until(
            client, lambda: runtime_setting("notes.max_length", int) == 600
        )

    def test_an_admin_value_wins_and_a_reset_returns_to_the_variable(
        self, client: TestClient, call: Call
    ) -> None:
        changed = call(
            "PUT", "/settings/notes.max_length", json={"value": 42, "reason": REASON}
        )
        assert (changed.json()["value"], changed.json()["source"]) == (42, "admin")
        assert wait_until(
            client, lambda: runtime_setting("notes.max_length", int) == 42
        )

        r = call("POST", "/settings/notes.max_length/reset", json=RESET)

        assert r.status_code == 200, r.text
        assert (r.json()["value"], r.json()["source"]) == (600, "env")
        assert wait_until(
            client, lambda: runtime_setting("notes.max_length", int) == 600
        )


class TestReset:
    def test_returns_the_setting_to_its_default(self, call: Call, db: Db) -> None:
        call("PUT", "/settings/notes.mode", json={"value": "rich", "reason": REASON})

        r = call("POST", "/settings/notes.mode/reset", json=RESET)

        assert r.status_code == 200, r.text
        assert (r.json()["value"], r.json()["changed"]) == ("plain", False)
        assert db.scalar("SELECT count(*) FROM runtime_settings") == 0
        assert change_events(db, EVENT)[-1]["details"]["new"] is None  # ty: ignore[not-subscriptable]  # a JSONB dict

    def test_a_setting_not_changed_is_409(self, call: Call, db: Db) -> None:
        r = call("POST", "/settings/notes.mode/reset", json=RESET)

        assert_problem(r, 409, "setting_already_default")
        assert change_events(db, EVENT) == []

    def test_an_undeclared_setting_is_404(self, call: Call) -> None:
        r = call("POST", "/settings/notes.nothing/reset", json=RESET)

        assert_problem(r, 404, "setting_not_found")
