"""The signed-in user's sessions under `/users/me/sessions`: list and end one.

A session is one login's rotation family; its live row carries the device
data and the last activity, its first row the sign-in time. Ending one
revokes the family, so its refresh token stops working.
"""

import logging
import uuid
from datetime import datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient
from httpx2 import Response

from tests.helpers import (
    Db,
    Tokens,
    assert_problem,
    assert_rate_limited,
    audit_events,
    bearer,
    forge_expired_access_token,
    log_events,
    login,
    login_tokens,
    refresh_with,
    register_ok,
    user_id_of,
)

SESSIONS = "/api/v1/users/me/sessions"
FIRST_UA = "FirstBrowser/1.0"
SECOND_UA = "SecondBrowser/2.0"


def _login(client: TestClient, username: str, user_agent: str) -> Tokens:
    """Log in with a user agent and a device name; leaves the cookie jar empty."""
    r = login(
        client,
        username=username,
        headers={"User-Agent": user_agent, "X-Device-Name": f"{user_agent} device"},
    )
    assert r.status_code == 200, r.text
    refresh = r.cookies.get("refresh_token")
    assert refresh
    client.cookies.clear()
    return Tokens(access=r.json()["access_token"], refresh=refresh)


def _list(client: TestClient, access: str, **params: str | int) -> dict[str, Any]:
    r = client.get(SESSIONS, headers=bearer(access), params=params)
    assert r.status_code == 200, r.text
    body: dict[str, Any] = r.json()
    return body


def _family_of(db: Db, username: str, user_agent: str) -> str:
    """The family id of the live session a login with `user_agent` created."""
    return str(
        db.scalar(
            "SELECT s.family_id FROM sessions s JOIN users u ON u.id = s.user_id "
            "WHERE u.username = :u AND s.user_agent = :ua AND NOT s.is_revoked",
            u=username,
            ua=user_agent,
        )
    )


def _delete(client: TestClient, access: str, session_id: str) -> Response:
    return client.delete(f"{SESSIONS}/{session_id}", headers=bearer(access))


@pytest.fixture
def alice(client: TestClient) -> None:
    register_ok(client, username="alice")


@pytest.mark.usefixtures("alice")
class TestList:
    def test_two_logins_are_listed_newest_first_with_their_device_data(
        self, client: TestClient
    ) -> None:
        _login(client, "alice", FIRST_UA)
        second = _login(client, "alice", SECOND_UA)

        body = _list(client, second.access)

        assert body["next_cursor"] is None
        newest, oldest = body["items"]
        assert newest["user_agent"] == SECOND_UA
        assert newest["device_name"] == f"{SECOND_UA} device"
        assert newest["current"] is True
        assert oldest["user_agent"] == FIRST_UA
        assert oldest["current"] is False
        for item in (newest, oldest):
            assert item["ip_address"] == "testclient"
            assert item["amr"] == ["pwd"]
            assert item["signed_in_at"] == item["last_active_at"]
            assert datetime.fromisoformat(item["expires_at"]) > datetime.fromisoformat(
                item["signed_in_at"]
            )
        assert uuid.UUID(newest["id"]).version == 7

    def test_current_follows_the_access_token(self, client: TestClient) -> None:
        first = _login(client, "alice", FIRST_UA)
        _login(client, "alice", SECOND_UA)

        items = _list(client, first.access)["items"]

        assert [item["current"] for item in items] == [False, True]

    def test_a_refresh_keeps_the_sign_in_time_and_moves_the_last_activity(
        self, client: TestClient, db: Db
    ) -> None:
        tokens = _login(client, "alice", FIRST_UA)
        # An hour back, so the refresh's row is later by any clock.
        db.execute("UPDATE sessions SET created_at = created_at - interval '1 hour'")
        [before] = _list(client, tokens.access)["items"]

        r, rotated = refresh_with(client, tokens.refresh)
        assert rotated is not None, r.text
        [after] = _list(client, rotated.access)["items"]

        assert after["id"] == before["id"]
        assert after["signed_in_at"] == before["signed_in_at"]
        assert datetime.fromisoformat(after["last_active_at"]) > datetime.fromisoformat(
            before["last_active_at"]
        )
        assert after["expires_at"] == before["expires_at"]
        assert after["current"] is True
        # The device data is the refresh's: TestClient's default user agent.
        assert before["user_agent"] == FIRST_UA
        assert after["user_agent"] == "testclient"

    def test_revoked_and_expired_sessions_are_not_listed(
        self, client: TestClient, db: Db
    ) -> None:
        logged_out = _login(client, "alice", "LoggedOut/1.0")
        _login(client, "alice", "Expired/1.0")
        current = _login(client, "alice", "Current/1.0")
        r = client.post(
            "/api/v1/auth/logout",
            headers={"Cookie": f"refresh_token={logged_out.refresh}"},
        )
        assert r.status_code == 204, r.text
        db.execute(
            "UPDATE sessions SET expires_at = now() - interval '1 second' "
            "WHERE user_agent = 'Expired/1.0'"
        )

        items = _list(client, current.access)["items"]

        assert [item["user_agent"] for item in items] == ["Current/1.0"]

    def test_other_users_sessions_are_not_listed(self, client: TestClient) -> None:
        register_ok(client, username="bob")
        login_tokens(client, "bob")
        tokens = _login(client, "alice", FIRST_UA)

        items = _list(client, tokens.access)["items"]

        assert [item["user_agent"] for item in items] == [FIRST_UA]

    def test_pages_follow_the_cursor_to_the_end(self, client: TestClient) -> None:
        agents = ["One/1", "Two/2", "Three/3"]
        tokens = [_login(client, "alice", agent) for agent in agents]

        first = _list(client, tokens[-1].access, limit=2)
        assert first["next_cursor"] is not None
        second = _list(client, tokens[-1].access, limit=2, cursor=first["next_cursor"])

        assert second["next_cursor"] is None
        listed = [item["user_agent"] for item in first["items"] + second["items"]]
        assert listed == ["Three/3", "Two/2", "One/1"]


@pytest.mark.usefixtures("alice")
class TestRevoke:
    def test_ending_another_session_revokes_it_and_audits(
        self, client: TestClient, db: Db, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.INFO)
        other = _login(client, "alice", FIRST_UA)
        current = _login(client, "alice", SECOND_UA)
        family = _family_of(db, "alice", FIRST_UA)
        kept = _family_of(db, "alice", SECOND_UA)

        r = _delete(client, current.access, family)

        assert r.status_code == 204, r.text
        assert r.content == b""
        r, _ = refresh_with(client, other.refresh)
        assert_problem(r, 401, "invalid_refresh_token")
        r, rotated = refresh_with(client, current.refresh)
        assert rotated is not None, r.text
        assert (
            db.scalar(
                "SELECT revoke_reason FROM sessions WHERE family_id = :f", f=family
            )
            == "user_revoked"
        )
        [event] = audit_events(db, "users.session_revoked", "alice")
        assert event["actor_type"] == "user"
        assert event["details"] == {"reason": "user_revoked", "family_id": family}
        assert event["user_agent"] == "testclient"
        [logged] = log_events(caplog, "users.session_revoked")
        assert logged["user_id"] == user_id_of(db, "alice")
        assert [item["id"] for item in _list(client, rotated.access)["items"]] == [kept]

    def test_ending_the_calling_session_is_allowed(
        self, client: TestClient, db: Db
    ) -> None:
        tokens = _login(client, "alice", FIRST_UA)

        r = _delete(client, tokens.access, _family_of(db, "alice", FIRST_UA))

        assert r.status_code == 204, r.text
        r, _ = refresh_with(client, tokens.refresh)
        assert_problem(r, 401, "invalid_refresh_token")

    def test_a_session_of_another_user_is_404_and_stays_live(
        self, client: TestClient, db: Db
    ) -> None:
        register_ok(client, username="bob")
        bob = _login(client, "bob", FIRST_UA)
        alice = _login(client, "alice", SECOND_UA)

        r = _delete(client, alice.access, _family_of(db, "bob", FIRST_UA))

        assert_problem(r, 404, "session_not_found")
        r, rotated = refresh_with(client, bob.refresh)
        assert rotated is not None, r.text
        assert audit_events(db, "users.session_revoked") == []

    def test_an_unknown_id_is_404(self, client: TestClient) -> None:
        tokens = _login(client, "alice", FIRST_UA)

        assert_problem(
            _delete(client, tokens.access, str(uuid.uuid7())), 404, "session_not_found"
        )

    def test_ending_a_session_twice_is_404(self, client: TestClient, db: Db) -> None:
        _login(client, "alice", FIRST_UA)
        current = _login(client, "alice", SECOND_UA)
        family = _family_of(db, "alice", FIRST_UA)
        assert _delete(client, current.access, family).status_code == 204

        assert_problem(
            _delete(client, current.access, family), 404, "session_not_found"
        )
        assert len(audit_events(db, "users.session_revoked", "alice")) == 1

    def test_an_expired_session_is_404_and_stays_unrevoked(
        self, client: TestClient, db: Db
    ) -> None:
        _login(client, "alice", FIRST_UA)
        current = _login(client, "alice", SECOND_UA)
        family = _family_of(db, "alice", FIRST_UA)
        db.execute(
            "UPDATE sessions SET expires_at = now() - interval '1 second' "
            "WHERE family_id = :f",
            f=family,
        )

        assert_problem(
            _delete(client, current.access, family), 404, "session_not_found"
        )
        assert (
            db.scalar("SELECT is_revoked FROM sessions WHERE family_id = :f", f=family)
            is False
        )

    def test_an_id_that_is_no_uuid_is_422(self, client: TestClient) -> None:
        tokens = _login(client, "alice", FIRST_UA)

        assert_problem(
            _delete(client, tokens.access, "not-a-uuid"), 422, "validation_error"
        )

    def test_the_rate_limit_counts_per_user(self, client: TestClient) -> None:
        tokens = _login(client, "alice", FIRST_UA)
        for _ in range(30):
            r = _delete(client, tokens.access, str(uuid.uuid7()))
            assert r.status_code == 404, r.text

        assert_rate_limited(
            _delete(client, tokens.access, str(uuid.uuid7())), window=15 * 60
        )
        register_ok(client, username="bob")
        bob = login_tokens(client, "bob")
        assert _delete(client, bob.access, str(uuid.uuid7())).status_code == 404


@pytest.mark.usefixtures("alice")
class TestAuthentication:
    @pytest.mark.parametrize("method", ["GET", "DELETE"])
    def test_missing_token_is_401(self, client: TestClient, method: str) -> None:
        r = client.request(method, _path(method))

        assert_problem(r, 401, "unauthorized")

    @pytest.mark.parametrize("method", ["GET", "DELETE"])
    def test_invalid_token_is_401(self, client: TestClient, method: str) -> None:
        r = client.request(method, _path(method), headers=bearer("not-a-jwt"))

        assert_problem(r, 401, "unauthorized")

    @pytest.mark.parametrize("method", ["GET", "DELETE"])
    def test_expired_token_is_401(
        self, client: TestClient, db: Db, method: str
    ) -> None:
        token = forge_expired_access_token(user_id_of(db, "alice"))

        r = client.request(method, _path(method), headers=bearer(token))

        assert_problem(r, 401, "unauthorized")

    @pytest.mark.parametrize("method", ["GET", "DELETE"])
    def test_a_forced_password_change_is_403(
        self, client: TestClient, db: Db, method: str
    ) -> None:
        tokens = _login(client, "alice", FIRST_UA)
        family = _family_of(db, "alice", FIRST_UA)
        db.execute("UPDATE users SET password_change_required = true")

        r = client.request(method, _path(method, family), headers=bearer(tokens.access))

        assert_problem(r, 403, "password_change_required")
        assert (
            db.scalar("SELECT is_revoked FROM sessions WHERE family_id = :f", f=family)
            is False
        )


def _path(method: str, session_id: str | None = None) -> str:
    if method == "GET":
        return SESSIONS
    return f"{SESSIONS}/{session_id or uuid.uuid7()}"
