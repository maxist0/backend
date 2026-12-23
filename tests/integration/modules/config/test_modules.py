"""The modules page and the kill switches through the admin API."""

import pytest
import redis.asyncio as redis
from fastapi.testclient import TestClient
from httpx2 import Response

from app.core import module_enabled
from tests.helpers import Db, assert_problem
from tests.integration.modules.config.conftest import (
    PROBE_ROUTE,
    REASON,
    REASON_TEXT,
    Call,
    change_events,
    wait_until,
)

EVENT = "core.flag_changed"


def _switch(call: Call, module: str, *, enabled: bool) -> Response:
    return call(
        "PUT", f"/kill-switches/{module}", json={"enabled": enabled, "reason": REASON}
    )


async def _unreachable(*_args: object, **_kwargs: object) -> object:
    raise redis.ConnectionError("probe")


class TestOverview:
    def test_lists_the_modules_in_order_with_their_switches(self, call: Call) -> None:
        r = call("GET", "/modules")

        assert r.status_code == 200, r.text
        body = r.json()
        assert [m["name"] for m in body["modules"]] == [
            "users",
            "auth",
            "permissions",
            "organizations",
            "audit",
            "config",
            "jobs",
            "admin",
            "notes",
        ]
        modules = {m["name"]: m for m in body["modules"]}
        for fixed in (
            "users",
            "auth",
            "permissions",
            "audit",
            "config",
            "jobs",
            "admin",
        ):
            assert modules[fixed]["can_disable"] is False
            assert modules[fixed]["kill_switch"] is None
        assert modules["notes"]["kill_switch"] == {
            "module": "notes",
            "flag": "module.notes.enabled",
            "enabled": True,
            "default": True,
            "differs_from_default": False,
            "updated_at": None,
        }
        assert modules["notes"]["log_level"]["source"] == "default"
        assert body["log_levels_available"] is True
        assert body["core_log_targets"][0]["target"] == "core"
        assert (
            body["default_level"] == body["modules"][0]["log_level"]["effective_level"]
        )

    def test_without_redis_it_still_shows_the_kill_switches(
        self, call: Call, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            "app.modules.config.service.modules.list_log_levels", _unreachable
        )

        body = call("GET", "/modules").json()

        assert body["log_levels_available"] is False
        assert body["core_log_targets"] == []
        notes = next(m for m in body["modules"] if m["name"] == "notes")
        assert notes["log_level"] is None
        assert notes["kill_switch"]["enabled"] is True


class TestKillSwitch:
    def test_switching_off_stops_the_module_and_on_brings_it_back(
        self, client: TestClient, call: Call
    ) -> None:
        assert client.get(PROBE_ROUTE).status_code == 200

        r = _switch(call, "notes", enabled=False)

        assert r.status_code == 200, r.text
        assert r.json()["enabled"] is False
        assert r.json()["differs_from_default"] is True
        assert r.json()["updated_at"] is not None
        assert wait_until(client, lambda: not module_enabled("notes"))
        assert_problem(client.get(PROBE_ROUTE), 503, "module_disabled")

        assert _switch(call, "notes", enabled=True).json()["enabled"] is True
        assert wait_until(client, lambda: module_enabled("notes"))
        assert client.get(PROBE_ROUTE).status_code == 200

    def test_records_the_reason(self, call: Call, db: Db) -> None:
        _switch(call, "notes", enabled=False)

        [event] = change_events(db, EVENT)
        assert event["actor_type"] == "admin"
        assert event["details"] == {
            "flag": "module.notes.enabled",
            "old_enabled": None,
            "old_rollout_percent": None,
            "new_enabled": False,
            "new_rollout_percent": None,
            "reason_category": "incident",
        }
        assert event["reason"] == REASON_TEXT

    def test_the_modules_page_shows_the_switched_state(self, call: Call) -> None:
        _switch(call, "notes", enabled=False)

        modules = {m["name"]: m for m in call("GET", "/modules").json()["modules"]}

        assert modules["notes"]["kill_switch"]["enabled"] is False

    @pytest.mark.parametrize("module", ["users", "config", "nothing", "module"])
    def test_a_module_without_a_switch_is_404(
        self, call: Call, db: Db, module: str
    ) -> None:
        assert_problem(
            _switch(call, module, enabled=False), 404, "kill_switch_not_found"
        )
        assert db.scalar("SELECT count(*) FROM runtime_flags") == 0

    def test_enabled_must_be_a_boolean(self, call: Call) -> None:
        r = call("PUT", "/kill-switches/notes", json={"enabled": 0, "reason": REASON})

        assert_problem(r, 422, "validation_error")
