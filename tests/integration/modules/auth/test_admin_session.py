"""The admin session (ADR 0021): sign-in, refresh, logout and the step-up.

The admin sign-in is the public one with the audience `admin`: a challenge
of one sign-in never completes the other, a refresh token of one is unknown
to the other, and an access token of one is refused by the other's routes.
A TOTP code works once per 30-second step, so a test that needs a code after
the sign-in moves the clock with time_machine.
"""

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import pyotp
import pytest
import time_machine
from fastapi.testclient import TestClient
from httpx2 import Response
from sqlalchemy import RowMapping

from app.core import get_settings
from app.modules.users import service as users_service
from tests.helpers import (
    ADMIN_AUTH,
    ADMIN_REFRESH_COOKIE,
    PASSWORD,
    PLATFORM_ROLE_ASSIGNMENTS,
    CapturedEmails,
    Db,
    Tokens,
    admin_mfa_step,
    admin_password_step,
    admin_sign_in,
    app_of,
    assert_problem,
    audit_events,
    bearer,
    call_in_app,
    claims_of,
    enrol_totp,
    insert_platform_role,
    keyed,
    login,
    mfa_step,
    new_idempotency_key,
    next_totp_code,
    password_step,
    pseudonym_of,
    refresh_with,
    register_ok,
    register_verified,
    user_id_of,
    wrong_totp_code,
)

STEP_UP = f"{ADMIN_AUTH}/step-up"
ADMIN_ME = "/api/v1/admin/users/me"


@dataclass(frozen=True)
class Staff:
    """A verified account with TOTP and a platform role."""

    id: str
    secret: str
    recovery_codes: list[str]


@pytest.fixture
def staff(client: TestClient, db: Db, captured_emails: CapturedEmails) -> Staff:
    register_verified(client, captured_emails)
    enrolled = enrol_totp(client)
    user_id = user_id_of(db, "alice")
    insert_platform_role(db, user_id, "superadmin")
    # The enrolment's own session would show up in every session count below.
    db.execute(
        "UPDATE sessions SET is_revoked = true, revoked_at = now(), "
        "revoke_reason = 'logout'"
    )
    client.cookies.clear()
    return Staff(user_id, enrolled.secret, enrolled.recovery_codes)


def admin_refresh_with(
    client: TestClient, refresh_token: str
) -> tuple[Response, Tokens | None]:
    """POST /admin/auth/refresh with an explicit admin cookie; clears the jar."""
    r = client.post(
        f"{ADMIN_AUTH}/refresh",
        headers={"Cookie": f"{ADMIN_REFRESH_COOKIE}={refresh_token}"},
    )
    new_refresh = r.cookies.get(ADMIN_REFRESH_COOKIE)
    client.cookies.clear()
    if r.status_code != 200:
        return r, None
    assert new_refresh
    return r, Tokens(access=r.json()["access_token"], refresh=new_refresh)


def live_sessions(db: Db, user_id: str, audience: str) -> Sequence[RowMapping]:
    """The live sessions of one user and audience, oldest first."""
    return db.rows(
        "SELECT id, family_id, auth_time, created_at, family_expires_at, "
        "expires_at FROM sessions WHERE user_id = CAST(:u AS uuid) "
        "AND audience = :a AND NOT is_revoked ORDER BY created_at",
        u=user_id,
        a=audience,
    )


def failed_attempts(db: Db, user_id: str) -> int:
    return int(
        db.scalar(
            "SELECT failed_login_attempts FROM users WHERE id = CAST(:u AS uuid)",
            u=user_id,
        )
    )


class TestSignIn:
    @pytest.mark.usefixtures("staff")
    def test_the_password_step_always_answers_with_a_challenge(
        self, client: TestClient
    ) -> None:
        r = admin_password_step(client)

        assert r.status_code == 200, r.text
        body = r.json()
        assert set(body) == {"mfa_required", "challenge_token", "expires_in", "methods"}
        assert body["mfa_required"] is True
        assert body["methods"] == ["totp", "recovery_code"]
        assert "set-cookie" not in r.headers

    def test_the_mfa_step_opens_an_admin_session(
        self, client: TestClient, db: Db, staff: Staff
    ) -> None:
        r = admin_mfa_step(
            client, admin_password_step(client).json(), next_totp_code(staff.secret)
        )

        assert r.status_code == 200, r.text
        body = r.json()
        assert set(body) == {
            "access_token",
            "token_type",
            "expires_in",
            "mfa_required",
            "user",
            "password_change_required",
        }
        assert body["user"]["id"] == staff.id
        claims = claims_of(body["access_token"])
        assert claims["aud"] == get_settings().admin_audience
        assert claims["amr"] == ["pwd", "otp", "mfa"]
        assert abs(claims["auth_time"] - claims["iat"]) <= 1
        cookie = r.headers["set-cookie"]
        assert cookie.startswith(f"{ADMIN_REFRESH_COOKIE}=")
        assert "Path=/api/v1/admin/auth" in cookie
        assert "HttpOnly" in cookie
        assert "samesite=strict" in cookie.lower()
        assert "Domain" not in cookie
        [session] = live_sessions(db, staff.id, "admin")
        family = session["family_expires_at"] - session["created_at"]
        hours = timedelta(hours=get_settings().ADMIN_SESSION_MAX_HOURS)
        assert abs(family - hours) < timedelta(seconds=5)
        assert abs(session["auth_time"] - session["created_at"]) < timedelta(seconds=5)
        assert live_sessions(db, staff.id, "user") == []
        [event] = audit_events(db, "auth.admin_login_success", "alice")
        assert event["actor_type"] == "user"
        assert event["details"]["mfa"] == "totp"

    def test_the_admin_token_does_not_open_the_public_api(
        self, client: TestClient, staff: Staff
    ) -> None:
        admin = admin_sign_in(client, "alice", staff.secret)

        assert client.get(ADMIN_ME, headers=bearer(admin.access)).json()["id"] == (
            staff.id
        )
        r = client.get("/api/v1/users/me", headers=bearer(admin.access))
        assert r.status_code == 401, r.text

    @pytest.mark.parametrize("case", ["wrong_password", "no_platform_role", "no_mfa"])
    def test_every_refusal_is_the_same_401(
        self,
        client: TestClient,
        db: Db,
        captured_emails: CapturedEmails,
        case: str,
    ) -> None:
        """No role and no second factor look like a wrong password."""
        register_verified(client, captured_emails)
        user_id = user_id_of(db, "alice")
        if case != "no_platform_role":
            insert_platform_role(db, user_id, "admin")
        if case != "no_mfa":
            enrol_totp(client)
            client.cookies.clear()
        password = "WrongPassword1!" if case == "wrong_password" else PASSWORD

        r = admin_password_step(client, password=password)
        unknown = admin_password_step(client, "nobody")

        assert_problem(r, 401, "invalid_credentials")
        assert {k: v for k, v in r.json().items() if k != "request_id"} == {
            k: v for k, v in unknown.json().items() if k != "request_id"
        }
        assert r.headers["www-authenticate"] == unknown.headers["www-authenticate"]
        if case == "wrong_password":
            assert failed_attempts(db, user_id) == 1
            assert audit_events(db, "auth.admin_login_failed", "alice") == []
        else:
            assert failed_attempts(db, user_id) == 0
            [event] = audit_events(db, "auth.admin_login_failed", "alice")
            assert event["details"]["reason"] == case
            assert event["actor_type"] == "anonymous"
        assert db.scalar("SELECT count(*) FROM login_challenges") == 0

    def test_a_role_that_ended_before_the_mfa_step_refuses_it(
        self, client: TestClient, db: Db, staff: Staff
    ) -> None:
        challenge = admin_password_step(client).json()
        db.execute("UPDATE platform_role_assignments SET revoked_at = now()")

        r = admin_mfa_step(client, challenge, next_totp_code(staff.secret))

        assert_problem(r, 401, "login_challenge_invalid")
        assert live_sessions(db, staff.id, "admin") == []
        [event] = audit_events(db, "auth.admin_login_failed", "alice")
        assert event["details"] == {"reason": "no_platform_role", "step": "mfa"}

    def test_a_public_challenge_does_not_finish_an_admin_sign_in(
        self, client: TestClient, db: Db, staff: Staff
    ) -> None:
        public = password_step(client)

        r = admin_mfa_step(client, public, next_totp_code(staff.secret))

        assert_problem(r, 401, "login_challenge_invalid")
        assert live_sessions(db, staff.id, "admin") == []

    def test_an_admin_challenge_does_not_finish_a_public_sign_in(
        self, client: TestClient, db: Db, staff: Staff
    ) -> None:
        admin = admin_password_step(client).json()

        r = mfa_step(client, admin, next_totp_code(staff.secret))

        assert_problem(r, 401, "login_challenge_invalid")
        assert live_sessions(db, staff.id, "user") == []


class TestRefreshAndLogout:
    def test_a_refresh_rotates_and_keeps_auth_time_and_the_family_end(
        self, client: TestClient, db: Db, staff: Staff
    ) -> None:
        admin = admin_sign_in(client, "alice", staff.secret)
        [first] = live_sessions(db, staff.id, "admin")

        # A minute later, so a renewed `auth_time` (the column's default
        # `now()` included) would differ from the sign-in's.
        db.execute(
            "UPDATE sessions SET auth_time = auth_time - interval '1 minute' "
            "WHERE user_id = CAST(:u AS uuid)",
            u=staff.id,
        )
        r, tokens = admin_refresh_with(client, admin.refresh)

        assert r.status_code == 200, r.text
        assert tokens is not None
        [second] = live_sessions(db, staff.id, "admin")
        assert second["id"] != first["id"]
        assert second["family_id"] == first["family_id"]
        assert second["auth_time"] == first["auth_time"] - timedelta(minutes=1)
        assert second["family_expires_at"] == first["family_expires_at"]
        claims = claims_of(tokens.access)
        assert claims["aud"] == get_settings().admin_audience
        assert claims["auth_time"] == int(second["auth_time"].timestamp())
        assert claims["auth_time"] < claims_of(admin.access)["auth_time"]

    def test_the_session_ends_with_its_family(
        self, client: TestClient, db: Db, staff: Staff
    ) -> None:
        admin = admin_sign_in(client, "alice", staff.secret)
        db.execute(
            "UPDATE sessions SET expires_at = now() - interval '1 second', "
            "family_expires_at = now() - interval '1 second'"
        )

        r, _ = admin_refresh_with(client, admin.refresh)

        assert_problem(r, 401, "invalid_refresh_token")

    def test_an_admin_cookie_does_nothing_at_the_public_refresh(
        self, client: TestClient, db: Db, staff: Staff
    ) -> None:
        admin = admin_sign_in(client, "alice", staff.secret)

        r, _ = refresh_with(client, admin.refresh)

        assert_problem(r, 401, "invalid_refresh_token")
        assert len(live_sessions(db, staff.id, "admin")) == 1
        assert admin_refresh_with(client, admin.refresh)[0].status_code == 200

    def test_a_public_cookie_does_nothing_at_the_admin_refresh(
        self, client: TestClient, db: Db, staff: Staff
    ) -> None:
        public = login_tokens_mfa(client, staff)

        r, _ = admin_refresh_with(client, public.refresh)

        assert_problem(r, 401, "invalid_refresh_token")
        assert len(live_sessions(db, staff.id, "user")) == 1
        assert refresh_with(client, public.refresh)[0].status_code == 200

    def test_a_refresh_after_the_role_ended_revokes_the_session(
        self, client: TestClient, db: Db, staff: Staff
    ) -> None:
        admin = admin_sign_in(client, "alice", staff.secret)
        db.execute("UPDATE platform_role_assignments SET revoked_at = now()")

        r, _ = admin_refresh_with(client, admin.refresh)

        assert_problem(r, 401, "invalid_refresh_token")
        assert f"{ADMIN_REFRESH_COOKIE}=" in r.headers["set-cookie"]
        assert live_sessions(db, staff.id, "admin") == []
        assert db.scalar(
            "SELECT revoke_reason FROM sessions WHERE audience = 'admin'"
        ) == ("platform_role_ended")

    def test_the_admin_logout_ends_only_the_admin_session(
        self, client: TestClient, db: Db, staff: Staff
    ) -> None:
        public = login_tokens_mfa(client, staff)
        admin = admin_sign_in(client, "alice", staff.secret)

        r = client.post(
            f"{ADMIN_AUTH}/logout",
            headers={"Cookie": f"{ADMIN_REFRESH_COOKIE}={admin.refresh}"},
        )

        assert r.status_code == 204, r.text
        assert f"{ADMIN_REFRESH_COOKIE}=" in r.headers["set-cookie"]
        assert live_sessions(db, staff.id, "admin") == []
        assert len(live_sessions(db, staff.id, "user")) == 1
        assert refresh_with(client, public.refresh)[0].status_code == 200

    def test_the_public_logout_does_not_know_the_admin_cookie(
        self, client: TestClient, db: Db, staff: Staff
    ) -> None:
        admin = admin_sign_in(client, "alice", staff.secret)

        r = client.post(
            "/api/v1/auth/logout", headers={"Cookie": f"refresh_token={admin.refresh}"}
        )

        assert_problem(r, 400, "session_not_found")
        assert len(live_sessions(db, staff.id, "admin")) == 1

    def test_logout_all_ends_the_admin_session_too(
        self, client: TestClient, db: Db, staff: Staff
    ) -> None:
        public = login_tokens_mfa(client, staff)
        admin_sign_in(client, "alice", staff.secret)

        r = client.post("/api/v1/auth/logout-all", headers=bearer(public.access))

        assert r.status_code == 204, r.text
        assert live_sessions(db, staff.id, "admin") == []

    def test_the_session_list_shows_only_public_sessions(
        self, client: TestClient, staff: Staff
    ) -> None:
        public = login_tokens_mfa(client, staff)
        admin_sign_in(client, "alice", staff.secret)

        r = client.get("/api/v1/users/me/sessions", headers=bearer(public.access))

        assert r.status_code == 200, r.text
        assert [item["current"] for item in r.json()["items"]] == [True]


def backdate(db: Db, *, created: str, auth_time: str | None = None) -> None:
    """Move the live sessions' issuance (`created_at`, `auth_time`) into the past."""
    db.execute(
        "UPDATE sessions SET created_at = now() - CAST(:c AS interval), "
        "auth_time = now() - CAST(:a AS interval) WHERE NOT is_revoked",
        c=created,
        a=auth_time or created,
    )


class TestIdleTimeout:
    def test_the_admin_access_token_lives_the_admin_lifetime(
        self, client: TestClient, staff: Staff
    ) -> None:
        r = admin_mfa_step(
            client, admin_password_step(client).json(), next_totp_code(staff.secret)
        )

        minutes = get_settings().ADMIN_ACCESS_TOKEN_EXPIRE_MINUTES
        assert r.json()["expires_in"] == minutes * 60
        claims = claims_of(r.json()["access_token"])
        assert claims["exp"] - claims["iat"] == minutes * 60

    def test_a_refresh_inside_the_window_rotates(
        self, client: TestClient, db: Db, staff: Staff
    ) -> None:
        admin = admin_sign_in(client, "alice", staff.secret)
        backdate(db, created="9 minutes")

        r, _ = admin_refresh_with(client, admin.refresh)

        assert r.status_code == 200, r.text

    def test_a_refresh_after_the_window_ends_the_session(
        self, client: TestClient, db: Db, staff: Staff
    ) -> None:
        admin = admin_sign_in(client, "alice", staff.secret)
        backdate(db, created="11 minutes")

        r, _ = admin_refresh_with(client, admin.refresh)

        assert_problem(r, 401, "invalid_refresh_token")
        assert f"{ADMIN_REFRESH_COOKIE}=" in r.headers["set-cookie"]
        assert live_sessions(db, staff.id, "admin") == []
        assert db.scalar(
            "SELECT revoke_reason FROM sessions WHERE audience = 'admin'"
        ) == ("admin_idle_timeout")
        [event] = [
            e
            for e in audit_events(db, "auth.session_revoked", "alice")
            if e["details"]["reason"] == "admin_idle_timeout"
        ]
        assert event["actor_type"] == "system"
        assert event["details"]["audience"] == "admin"
        # A retry with the same cookie is a plain 401, not reuse.
        assert_problem(
            admin_refresh_with(client, admin.refresh)[0], 401, ("invalid_refresh_token")
        )

    def test_a_step_up_counts_as_activity(
        self, client: TestClient, db: Db, staff: Staff
    ) -> None:
        admin = admin_sign_in(client, "alice", staff.secret)
        backdate(db, created="11 minutes", auth_time="1 minute")

        r, _ = admin_refresh_with(client, admin.refresh)

        assert r.status_code == 200, r.text

    def test_a_public_session_has_no_idle_timeout(
        self, client: TestClient, db: Db, staff: Staff
    ) -> None:
        public = login_tokens_mfa(client, staff)
        backdate(db, created="2 days")

        r, _ = refresh_with(client, public.refresh)

        assert r.status_code == 200, r.text


def login_tokens_mfa(client: TestClient, staff: Staff) -> Tokens:
    """A public sign-in with a recovery code, leaving the TOTP steps unused."""
    r = mfa_step(
        client, password_step(client), staff.recovery_codes.pop(), "recovery_code"
    )
    assert r.status_code == 200, r.text
    refresh = r.cookies.get("refresh_token")
    assert refresh
    client.cookies.clear()
    return Tokens(access=r.json()["access_token"], refresh=refresh)


class TestStepUp:
    def _stale_grant(
        self, client: TestClient, admin: Tokens, body: dict[str, str], key: str
    ) -> Response:
        return client.post(
            PLATFORM_ROLE_ASSIGNMENTS,
            json=body,
            headers=keyed(key, bearer(admin.access)),
        )

    def test_a_sensitive_route_asks_for_it_and_accepts_the_retry(
        self,
        client: TestClient,
        db: Db,
        staff: Staff,
        captured_emails: CapturedEmails,
    ) -> None:
        register_verified(client, captured_emails, "bob")
        enrol_totp(client, "bob")
        client.cookies.clear()
        bob = user_id_of(db, "bob")
        admin = admin_sign_in(client, "alice", staff.secret)
        body = {"user_id": bob, "role": "support"}
        key = new_idempotency_key()
        minutes = get_settings().STEP_UP_MAX_AGE_MINUTES

        with time_machine.travel(datetime.now(UTC) + timedelta(minutes=minutes + 1)):
            # The sign-in's access token has run out; a refresh keeps the
            # sign-in's `auth_time`.
            _, refreshed = admin_refresh_with(client, admin.refresh)
            assert refreshed is not None
            refused = self._stale_grant(client, refreshed, body, key)
            r = client.post(
                STEP_UP,
                json={"method": "totp", "code": pyotp.TOTP(staff.secret).now()},
                headers=bearer(refreshed.access),
            )
            assert r.status_code == 200, r.text
            stepped = Tokens(access=r.json()["access_token"], refresh=refreshed.refresh)
            granted = self._stale_grant(client, stepped, body, key)

        assert_problem(refused, 403, "step_up_required")
        assert set(r.json()) == {"access_token", "token_type", "expires_in"}
        assert "set-cookie" not in r.headers
        old, new = claims_of(admin.access), claims_of(stepped.access)
        assert new["sid"] == old["sid"]
        assert new["auth_time"] > old["auth_time"]
        [session] = live_sessions(db, staff.id, "admin")
        assert int(session["auth_time"].timestamp()) == new["auth_time"]
        assert granted.status_code == 201, granted.text
        [event] = audit_events(db, "auth.step_up", "alice")
        assert event["details"] == {"mfa": "totp"}

    def test_a_refresh_after_the_step_up_keeps_its_auth_time(
        self, client: TestClient, staff: Staff
    ) -> None:
        admin = admin_sign_in(client, "alice", staff.secret)
        with time_machine.travel(datetime.now(UTC) + timedelta(minutes=2)):
            r = client.post(
                STEP_UP,
                json={"method": "totp", "code": pyotp.TOTP(staff.secret).now()},
                headers=bearer(admin.access),
            )
            assert r.status_code == 200, r.text
            stepped = claims_of(r.json()["access_token"])["auth_time"]

            _, tokens = admin_refresh_with(client, admin.refresh)

        assert tokens is not None
        assert claims_of(tokens.access)["auth_time"] == stepped

    def test_a_wrong_code_is_400_and_counts_towards_the_lock(
        self, client: TestClient, db: Db, staff: Staff
    ) -> None:
        admin = admin_sign_in(client, "alice", staff.secret)
        [before] = live_sessions(db, staff.id, "admin")

        r = client.post(
            STEP_UP,
            json={"method": "totp", "code": wrong_totp_code(staff.secret)},
            headers=bearer(admin.access),
        )

        assert_problem(r, 400, "wrong_mfa_code")
        assert "www-authenticate" not in r.headers
        assert failed_attempts(db, staff.id) == 1
        [after] = live_sessions(db, staff.id, "admin")
        assert after["auth_time"] == before["auth_time"]
        [event] = audit_events(db, "users.login_failed", "alice")
        assert event["details"]["context"] == "step_up"
        assert event["details"]["reason"] == "wrong_mfa_code"
        assert audit_events(db, "auth.step_up", "alice") == []

    def test_a_locked_account_gets_the_wrong_code_answer_for_any_code(
        self, client: TestClient, db: Db, staff: Staff
    ) -> None:
        admin = admin_sign_in(client, "alice", staff.secret)
        db.execute(
            "UPDATE users SET is_locked = true, "
            "locked_until = now() + interval '10 minutes'"
        )

        with time_machine.travel(datetime.now(UTC) + timedelta(minutes=2)):
            r = client.post(
                STEP_UP,
                json={"method": "totp", "code": pyotp.TOTP(staff.secret).now()},
                headers=bearer(admin.access),
            )

        assert_problem(r, 400, "wrong_mfa_code")
        assert audit_events(db, "auth.step_up", "alice") == []

    def test_a_recovery_code_works_once(self, client: TestClient, staff: Staff) -> None:
        admin = admin_sign_in(client, "alice", staff.secret)
        code = staff.recovery_codes[0]

        def step_up() -> Response:
            return client.post(
                STEP_UP,
                json={"method": "recovery_code", "code": code},
                headers=bearer(admin.access),
            )

        assert step_up().status_code == 200
        assert_problem(step_up(), 400, "wrong_mfa_code")

    def test_a_public_token_is_refused(self, client: TestClient, staff: Staff) -> None:
        public = login_tokens_mfa(client, staff)

        r = client.post(
            STEP_UP,
            json={"method": "totp", "code": next_totp_code(staff.secret)},
            headers=bearer(public.access),
        )

        assert r.status_code == 401, r.text

    def test_an_ended_session_cannot_step_up(
        self, client: TestClient, db: Db, staff: Staff
    ) -> None:
        admin = admin_sign_in(client, "alice", staff.secret)
        client.post(
            f"{ADMIN_AUTH}/logout",
            headers={"Cookie": f"{ADMIN_REFRESH_COOKIE}={admin.refresh}"},
        )

        with time_machine.travel(datetime.now(UTC) + timedelta(minutes=2)):
            r = client.post(
                STEP_UP,
                json={"method": "totp", "code": pyotp.TOTP(staff.secret).now()},
                headers=bearer(admin.access),
            )

        assert r.status_code == 401, r.text
        assert failed_attempts(db, staff.id) == 0

    def test_an_unknown_field_is_refused(
        self, client: TestClient, staff: Staff
    ) -> None:
        admin = admin_sign_in(client, "alice", staff.secret)

        r = client.post(
            STEP_UP,
            json={"method": "totp", "code": "123456", "extra": 1},
            headers=bearer(admin.access),
        )

        assert_problem(r, 422, "validation_error")


def test_admin_actions_name_the_admin_in_the_audit_trail(
    client: TestClient, db: Db, staff: Staff
) -> None:
    """The actor is the admin's pseudonym, not only the type `admin`."""
    register_ok(client, username="bob")
    bob = user_id_of(db, "bob")
    factory = app_of(client).state.session_factory

    async def lock() -> bool:
        async with factory() as session:
            return await users_service.admin_lock_user(
                session, uuid.UUID(bob), actor_id=uuid.UUID(staff.id)
            )

    assert call_in_app(client, lock)

    [event] = audit_events(db, "users.account_locked", "bob")
    assert event["actor_type"] == "admin"
    assert str(event["actor_pseudonym"]) == pseudonym_of(db, staff.id)
    assert login(client, username="bob").status_code == 401
