"""A forced password change makes the account a restricted session.

Login and refresh work and say so (`password_change_required`); every route
with `CurrentUser` answers 403 `password_change_required` until the
password is changed, except the profile, the password change and the
logouts. A change or a reset clears it. `OptionalUser` and the idempotency
scope treat the account as anonymous, so a replay never hands it an answer
stored before the restriction.
"""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest
import time_machine
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient
from httpx2 import Response

from app.core import get_settings, rate_limit
from app.modules.users import OptionalUser, by_user
from tests.helpers import (
    NEW_PASSWORD,
    PASSWORD,
    CapturedEmails,
    Db,
    Tokens,
    bearer,
    change_email,
    change_password,
    idempotency_rows,
    keyed,
    login,
    login_tokens,
    new_idempotency_key,
    new_test_client,
    refresh_with,
    register_ok,
    request_reset,
    reset_password,
)

ME = "/api/v1/users/me"
RESEND = "/api/v1/auth/email/verify/resend"
FORCE = "UPDATE users SET password_change_required = true"

probe = APIRouter(prefix="/probe-restriction", tags=["probe"])


@probe.get("/optional-user", summary="Who is signed in")
async def who_is_signed_in(user: OptionalUser) -> dict[str, str | None]:
    """The username of an `OptionalUser`, or None."""
    return {"username": user.username if user is not None else None}


@probe.post(
    "/limited-by-user",
    summary="Use only the rate-limit key",
    dependencies=[rate_limit("probe.restriction.user", "100/minute", key=by_user)],
)
async def limited_by_user() -> dict[str, bool]:
    """A route whose only use of the user is its rate-limit key."""
    return {"ok": True}


@pytest.fixture
def alice(client: TestClient, captured_emails: CapturedEmails) -> Tokens:
    """Alice, signed in ten seconds ago (older `iat` than a change now)."""
    register_ok(client, username="alice")
    assert captured_emails.of_kind("verify")
    with time_machine.travel(datetime.now(UTC) - timedelta(seconds=10)):
        return login_tokens(client, "alice")


def _assert_restricted(response: Response) -> None:
    assert response.status_code == 403, response.text
    assert response.json()["code"] == "password_change_required"


class TestLogin:
    @pytest.mark.usefixtures("captured_emails")
    def test_says_whether_a_password_change_is_required(
        self, client: TestClient, db: Db
    ) -> None:
        register_ok(client, username="alice")
        free = login(client, username="alice").json()
        db.execute(FORCE)

        forced = login(client, username="alice").json()

        assert free["password_change_required"] is False
        assert free["user"]["password_change_required"] is False
        assert forced["password_change_required"] is True
        assert forced["user"]["password_change_required"] is True


class TestRestrictedSession:
    def test_blocked_routes_answer_403_and_change_nothing(
        self,
        client: TestClient,
        db: Db,
        captured_emails: CapturedEmails,
        alice: Tokens,
    ) -> None:
        db.execute(FORCE)
        tokens_before = db.scalar("SELECT count(*) FROM email_tokens")
        mails_before = len(captured_emails)

        _assert_restricted(
            client.patch(ME, json={"display_name": "x"}, headers=bearer(alice.access))
        )
        _assert_restricted(change_email(client, alice.access, "new@example.com"))
        _assert_restricted(client.post(RESEND, headers=bearer(alice.access)))

        assert db.scalar("SELECT display_name FROM users") is None
        assert db.scalar("SELECT count(*) FROM email_tokens") == tokens_before
        assert len(captured_emails) == mails_before

    def test_the_profile_refresh_and_logout_all_stay_open(
        self, client: TestClient, db: Db, alice: Tokens
    ) -> None:
        db.execute(FORCE)

        me = client.get(ME, headers=bearer(alice.access))
        refreshed, tokens = refresh_with(client, alice.refresh)
        assert tokens is not None
        logout_all = client.post(
            "/api/v1/auth/logout-all", headers=bearer(tokens.access)
        )

        assert me.status_code == 200
        assert me.json()["password_change_required"] is True
        assert refreshed.status_code == 200
        assert logout_all.status_code == 204

    def test_logout_stays_open(self, client: TestClient, db: Db, alice: Tokens) -> None:
        db.execute(FORCE)

        r = client.post(
            "/api/v1/auth/logout", headers={"Cookie": f"refresh_token={alice.refresh}"}
        )

        assert r.status_code == 204

    def test_a_refused_token_is_401_before_403(
        self, client: TestClient, db: Db, alice: Tokens
    ) -> None:
        """The client refreshes on 401; a 403 would hide an outdated token."""
        db.execute(FORCE + ", password_changed_at = now()")

        r = client.patch(ME, json={"display_name": "x"}, headers=bearer(alice.access))

        assert r.status_code == 401
        assert r.json()["code"] == "unauthorized"


class TestClearing:
    def test_a_password_change_ends_the_restriction(
        self, client: TestClient, db: Db, alice: Tokens
    ) -> None:
        db.execute(FORCE)

        assert (
            change_password(client, alice.access, PASSWORD, NEW_PASSWORD).status_code
            == 204
        )

        assert db.scalar("SELECT password_change_required FROM users") is False
        # The change outdates the caller's token: refresh once, then go on.
        _, tokens = refresh_with(client, alice.refresh)
        assert tokens is not None
        r = client.patch(ME, json={"display_name": "x"}, headers=bearer(tokens.access))
        assert r.status_code == 200
        assert r.json()["password_change_required"] is False

    def test_a_password_reset_ends_the_restriction(
        self, client: TestClient, db: Db, captured_emails: CapturedEmails, alice: Tokens
    ) -> None:
        assert alice.access
        db.execute(FORCE)
        token = request_reset(client, captured_emails)

        assert reset_password(client, token).status_code == 204

        assert db.scalar("SELECT password_change_required FROM users") is False
        relogin = login(client, username="alice", password=NEW_PASSWORD).json()
        assert relogin["password_change_required"] is False

    def test_a_failed_change_keeps_it(
        self, client: TestClient, db: Db, alice: Tokens
    ) -> None:
        db.execute(FORCE)

        r = change_password(client, alice.access, "WrongPassword1!", NEW_PASSWORD)

        assert r.status_code == 400
        assert db.scalar("SELECT password_change_required FROM users") is True


@pytest.fixture
def probe_client(app: FastAPI) -> Iterator[TestClient]:
    """The test app with a route that reads `OptionalUser`."""
    app.include_router(probe, prefix=get_settings().API_PREFIX)
    with new_test_client(app) as client:
        yield client


class TestOptionalUser:
    @pytest.mark.usefixtures("captured_emails")
    def test_a_restricted_session_is_anonymous(
        self, probe_client: TestClient, db: Db
    ) -> None:
        register_ok(probe_client, username="alice")
        access = login_tokens(probe_client, "alice").access
        url = "/api/v1/probe-restriction/optional-user"

        assert probe_client.get(url, headers=bearer(access)).json() == {
            "username": "alice"
        }
        db.execute(FORCE)
        assert probe_client.get(url, headers=bearer(access)).json() == {
            "username": None
        }


class TestIdempotency:
    def test_no_answer_stored_before_the_restriction_is_replayed(
        self, client: TestClient, db: Db, alice: Tokens
    ) -> None:
        """A replay skips `CurrentUser`; the scope must not find the old answer."""
        key = new_idempotency_key()
        body = {"display_name": "Alice"}
        first = client.patch(ME, json=body, headers=keyed(key, bearer(alice.access)))
        assert first.status_code == 200
        db.execute(FORCE)

        retry = client.patch(ME, json=body, headers=keyed(key, bearer(alice.access)))

        _assert_restricted(retry)
        assert "Idempotent-Replayed" not in retry.headers

    def test_a_refused_request_keeps_no_key(
        self, client: TestClient, db: Db, alice: Tokens
    ) -> None:
        db.execute(FORCE)
        key = new_idempotency_key()

        r = client.patch(
            ME, json={"display_name": "x"}, headers=keyed(key, bearer(alice.access))
        )

        _assert_restricted(r)
        assert idempotency_rows(db) == []

    def test_the_password_change_replays_after_the_restriction_ended(
        self, client: TestClient, db: Db, alice: Tokens
    ) -> None:
        """Lost answer: refresh, then retry with the same key; the 204 replays."""
        db.execute(FORCE)
        key = new_idempotency_key()
        body = {"current_password": PASSWORD, "new_password": NEW_PASSWORD}

        first = client.put(
            f"{ME}/password", json=body, headers=keyed(key, bearer(alice.access))
        )
        _, tokens = refresh_with(client, alice.refresh)
        assert tokens is not None
        retry = client.put(
            f"{ME}/password", json=body, headers=keyed(key, bearer(tokens.access))
        )

        assert first.status_code == 204
        assert retry.status_code == 204
        assert retry.headers["Idempotent-Replayed"] == "true"


class TestRateLimitKey:
    @pytest.mark.usefixtures("captured_emails")
    def test_by_user_alone_refuses_a_restricted_session(
        self, probe_client: TestClient, db: Db
    ) -> None:
        """`by_user` resolves the strict `CurrentUser`: 403 before the count."""
        register_ok(probe_client, username="alice")
        access = login_tokens(probe_client, "alice").access
        url = "/api/v1/probe-restriction/limited-by-user"

        assert probe_client.post(url, headers=bearer(access)).status_code == 200
        db.execute(FORCE)
        _assert_restricted(probe_client.post(url, headers=bearer(access)))
