"""`GET /api/v1/config`: the public flags and settings, without sign-in."""

import uuid

import pytest
from fastapi.testclient import TestClient

from app.core import flag_enabled, runtime_setting
from tests.helpers import app_of, bearer
from tests.integration.modules.config.conftest import (
    REASON,
    Call,
    PersonFactory,
    wait_until,
)

PUBLIC_CONFIG = "/api/v1/config"
DEFAULT_SETTINGS = {
    "config.frontend_analytics_enabled": False,
    "config.frontend_log_level": "warn",
}


class TestContent:
    def test_without_sign_in_it_shows_only_what_is_public(
        self, client: TestClient
    ) -> None:
        r = client.get(PUBLIC_CONFIG)

        assert r.status_code == 200, r.text
        assert r.json() == {
            "api_version": app_of(client).version,
            "flags": {"notes.pinning": False},
            "settings": DEFAULT_SETTINGS,
        }

    def test_kill_switches_and_private_values_stay_out(
        self, client: TestClient
    ) -> None:
        body = client.get(PUBLIC_CONFIG).json()

        assert "notes.beta" not in body["flags"]
        assert not any(name.startswith("module.") for name in body["flags"])
        assert "notes.max_length" not in body["settings"]
        assert "users.login_max_attempts" not in body["settings"]

    def test_the_answer_is_not_cached(self, client: TestClient) -> None:
        """Short caching would need a per-route header; headers are central."""
        r = client.get(PUBLIC_CONFIG)

        assert r.headers["cache-control"] == "no-store"


class TestChanges:
    def test_an_admin_change_shows_at_once(
        self, client: TestClient, call: Call
    ) -> None:
        call("PUT", "/flags/notes.pinning", json={"enabled": True, "reason": REASON})
        call(
            "PUT",
            "/settings/config.frontend_log_level",
            json={"value": "debug", "reason": REASON},
        )
        assert wait_until(
            client,
            lambda: (
                flag_enabled("notes.pinning")
                and runtime_setting("config.frontend_log_level", str) == "debug"
            ),
        )

        body = client.get(PUBLIC_CONFIG).json()

        assert body["flags"] == {"notes.pinning": True}
        assert body["settings"]["config.frontend_log_level"] == "debug"

    def test_a_flag_has_its_global_value_for_everyone(
        self,
        client: TestClient,
        call: Call,
        person: PersonFactory,
    ) -> None:
        """Overrides and rollouts apply only where the backend checks a user."""
        reader = person("reader")
        call(
            "PUT",
            f"/flags/notes.pinning/overrides/user/{reader.id}",
            json={"enabled": True, "reason": REASON},
        )
        call(
            "PUT",
            "/flags/notes.pinning",
            json={"enabled": False, "rollout_percent": 100, "reason": REASON},
        )
        assert wait_until(
            client,
            lambda: flag_enabled("notes.pinning", user_id=uuid.UUID(reader.id)),
        )

        r = client.get(PUBLIC_CONFIG, headers=bearer(reader.token))

        assert r.json()["flags"] == {"notes.pinning": False}


@pytest.fixture
def analytics_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """`RUNTIME_CONFIG_FRONTEND_ANALYTICS_ENABLED=true`, read when the app starts."""
    monkeypatch.setenv("RUNTIME_CONFIG_FRONTEND_ANALYTICS_ENABLED", "true")


@pytest.mark.usefixtures("analytics_from_env")
def test_a_public_setting_from_the_environment(client: TestClient) -> None:
    r = client.get(PUBLIC_CONFIG)

    assert r.json()["settings"]["config.frontend_analytics_enabled"] is True
