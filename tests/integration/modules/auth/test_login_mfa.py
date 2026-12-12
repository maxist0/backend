"""The sign-in with MFA: the password step's challenge and `POST /auth/login/mfa`.

Setting MFA up is tested in `tests/integration/modules/users/test_mfa.py`.
A code is accepted once per 30-second step, so a test that needs a third
code after the setup and the login moves the clock with time_machine.
"""

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pyotp
import pytest
import time_machine
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import get_settings
from app.modules.auth.tasks import cleanup_task
from app.modules.users import crud as users_crud
from tests.helpers import (
    MAXIMUM_LOGIN_ATTEMPTS,
    PASSWORD,
    CapturedEmails,
    Db,
    active_session_count,
    amr_of,
    assert_problem,
    audit_count,
    audit_events,
    bearer,
    change_email,
    enrol_totp,
    login,
    login_tokens,
    mfa_step,
    next_totp_code,
    password_step,
    refresh_with,
    register_verified,
    run_task,
    wrong_totp_code,
)

ALICE_MAIL = "alice@example.com"


@pytest.fixture
def alice(client: TestClient, captured_emails: CapturedEmails) -> None:
    """Alice, registered with a verified address (notices go to verified ones)."""
    register_verified(client, captured_emails)


@pytest.fixture
def two_codes_per_challenge() -> Iterator[None]:
    """`LOGIN_CHALLENGE_MAX_ATTEMPTS=2`; the service reads it per request."""
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("LOGIN_CHALLENGE_MAX_ATTEMPTS", "2")
        get_settings.cache_clear()
        try:
            yield
        finally:
            get_settings.cache_clear()


@pytest.mark.usefixtures("alice")
class TestPasswordOnly:
    def test_a_login_carries_pwd_and_refresh_keeps_it(self, client: TestClient) -> None:
        tokens = login_tokens(client, "alice")

        r, rotated = refresh_with(client, tokens.refresh)

        assert amr_of(tokens.access) == ["pwd"]
        assert r.status_code == 200, r.text
        assert rotated is not None
        assert amr_of(rotated.access) == ["pwd"]


@pytest.mark.usefixtures("alice")
class TestMfaStep:
    def test_the_password_step_answers_a_challenge_and_no_cookie(
        self, client: TestClient, db: Db
    ) -> None:
        enrol_totp(client)

        challenge = password_step(client)

        assert challenge["methods"] == ["totp", "recovery_code"]
        assert challenge["expires_in"] == 300
        assert "access_token" not in challenge
        assert client.cookies.get("refresh_token") is None
        assert audit_count(db, "auth.login_password_verified", "alice") == 1

    def test_a_totp_code_finishes_the_login(self, client: TestClient, db: Db) -> None:
        enrolled = enrol_totp(client)
        challenge = password_step(client)

        r = mfa_step(client, challenge, next_totp_code(enrolled.secret))

        assert r.status_code == 200, r.text
        body = r.json()
        assert body["user"]["username"] == "alice"
        assert body["mfa_required"] is False
        assert amr_of(body["access_token"]) == ["pwd", "otp", "mfa"]
        refresh = client.cookies.get("refresh_token")
        assert refresh
        _, rotated = refresh_with(client, refresh)
        assert rotated is not None
        assert amr_of(rotated.access) == ["pwd", "otp", "mfa"]
        [success] = [
            e
            for e in audit_events(db, "auth.login_success", "alice")
            if e["details"].get("mfa") == "totp"
        ]
        assert success["actor_type"] == "user"

    def test_a_code_works_once(self, client: TestClient) -> None:
        enrolled = enrol_totp(client)
        code = next_totp_code(enrolled.secret)
        assert mfa_step(client, password_step(client), code).status_code == 200
        client.cookies.clear()

        r = mfa_step(client, password_step(client), code)

        assert_problem(r, 401, "invalid_mfa_code")

    def test_a_recovery_code_works_once(
        self, client: TestClient, captured_emails: CapturedEmails
    ) -> None:
        enrolled = enrol_totp(client)
        typed = enrolled.recovery_codes[0].replace("-", "").lower()

        first = mfa_step(client, password_step(client), typed, "recovery_code")
        client.cookies.clear()
        again = mfa_step(client, password_step(client), typed, "recovery_code")

        assert first.status_code == 200, first.text
        assert amr_of(first.json()["access_token"]) == ["pwd", "mfa"]
        assert_problem(again, 401, "invalid_mfa_code")
        [notice] = captured_emails.of_kind("recovery_code_used")
        assert notice.to == ALICE_MAIL
        overview = client.get(
            "/api/v1/users/me/mfa", headers=bearer(first.json()["access_token"])
        )
        assert overview.json()["recovery_codes_remaining"] == 9

    def test_a_challenge_works_once(self, client: TestClient) -> None:
        enrolled = enrol_totp(client)
        challenge = password_step(client)
        r = mfa_step(client, challenge, next_totp_code(enrolled.secret))
        assert r.status_code == 200, r.text

        r = mfa_step(client, challenge, enrolled.recovery_codes[0], "recovery_code")

        assert_problem(r, 401, "login_challenge_invalid")

    def test_an_unknown_challenge_is_refused(self, client: TestClient) -> None:
        enrolled = enrol_totp(client)

        r = mfa_step(
            client, {"challenge_token": "unknown"}, next_totp_code(enrolled.secret)
        )

        assert_problem(r, 401, "login_challenge_invalid")

    def test_an_expired_challenge_is_refused(self, client: TestClient, db: Db) -> None:
        enrolled = enrol_totp(client)
        challenge = password_step(client)
        db.execute("UPDATE login_challenges SET expires_at = now() - interval '1 s'")

        r = mfa_step(client, challenge, next_totp_code(enrolled.secret))

        assert_problem(r, 401, "login_challenge_invalid")

    @pytest.mark.usefixtures("two_codes_per_challenge")
    def test_a_challenge_takes_a_bounded_number_of_codes(
        self, client: TestClient
    ) -> None:
        enrolled = enrol_totp(client)
        challenge = password_step(client)
        for _ in range(2):
            r = mfa_step(client, challenge, wrong_totp_code(enrolled.secret))
            assert_problem(r, 401, "invalid_mfa_code")

        r = mfa_step(client, challenge, next_totp_code(enrolled.secret))

        assert_problem(r, 401, "login_challenge_invalid")

    def test_wrong_codes_lock_the_account_like_wrong_passwords(
        self, client: TestClient, db: Db, captured_emails: CapturedEmails
    ) -> None:
        enrolled = enrol_totp(client)
        challenge = password_step(client)
        for _ in range(MAXIMUM_LOGIN_ATTEMPTS):
            r = mfa_step(client, challenge, wrong_totp_code(enrolled.secret))
            assert_problem(r, 401, "invalid_mfa_code")

        assert db.scalar("SELECT is_locked FROM users") is True
        assert_problem(login(client, username="alice"), 401, "invalid_credentials")
        [locked] = audit_events(db, "users.account_locked", "alice")
        assert locked["details"]["context"] == "login"
        assert captured_emails.of_kind("account_locked")
        failures = audit_events(db, "users.login_failed", "alice")
        assert {e["details"]["reason"] for e in failures} >= {"wrong_mfa_code"}

    def test_the_password_step_does_not_reset_the_failure_count(
        self, client: TestClient, db: Db
    ) -> None:
        enrolled = enrol_totp(client)
        r = mfa_step(client, password_step(client), wrong_totp_code(enrolled.secret))
        assert_problem(r, 401, "invalid_mfa_code")

        challenge = password_step(client)

        assert db.scalar("SELECT failed_login_attempts FROM users") == 1
        r = mfa_step(client, challenge, next_totp_code(enrolled.secret))
        assert r.status_code == 200, r.text
        assert db.scalar("SELECT failed_login_attempts FROM users") == 0

    @pytest.mark.parametrize(
        "change",
        [
            "password_changed_at = now()",
            "is_locked = true, locked_until = NULL",
            "is_active = false",
        ],
        ids=["password_changed", "admin_locked", "deactivated"],
    )
    def test_an_account_change_ends_the_challenge(
        self, client: TestClient, db: Db, change: str
    ) -> None:
        enrolled = enrol_totp(client)
        challenge = password_step(client)
        db.execute(f"UPDATE users SET {change}")

        r = mfa_step(client, challenge, next_totp_code(enrolled.secret))

        assert_problem(r, 401, "login_challenge_invalid")


@pytest.mark.usefixtures("alice")
class TestGuessBudget:
    """A known password must not buy more code guesses than the lock allows."""

    def test_a_right_password_does_not_reset_the_counted_codes(
        self, client: TestClient, db: Db
    ) -> None:
        enrolled = enrol_totp(client)
        challenge = password_step(client)
        for _ in range(MAXIMUM_LOGIN_ATTEMPTS - 1):
            r = mfa_step(client, challenge, wrong_totp_code(enrolled.secret))
            assert_problem(r, 401, "invalid_mfa_code")

        changed = change_email(client, enrolled.access, "new.alice@example.com")
        refused = client.post(
            "/api/v1/users/me/mfa/recovery-codes",
            json={
                "current_password": PASSWORD,
                "method": "totp",
                "code": wrong_totp_code(enrolled.secret),
            },
            headers=bearer(enrolled.access),
        )

        assert changed.status_code == 202, changed.text
        assert_problem(refused, 400, "wrong_mfa_code")
        assert db.scalar("SELECT is_locked FROM users") is True

    def test_a_login_overtaken_by_a_setup_gets_no_session(
        self, client: TestClient, db: Db, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        enrol_totp(client)
        sessions_before = active_session_count(db, "alice")
        real = users_crud.has_mfa
        answers = iter([False])

        async def _stale_first(session: AsyncSession, user_id: uuid.UUID) -> bool:
            # The login's check ran before the setup committed.
            stale = next(answers, None)
            return stale if stale is not None else await real(session, user_id)

        monkeypatch.setattr(users_crud, "has_mfa", _stale_first)

        r = login(client, username="alice")

        assert_problem(r, 401, "invalid_credentials")
        assert active_session_count(db, "alice") == sessions_before


@pytest.mark.usefixtures("alice")
def test_a_third_code_needs_a_later_step(client: TestClient) -> None:
    """The setup and the login spend two steps; a later step serves a third code."""
    enrolled = enrol_totp(client)
    r = mfa_step(client, password_step(client), next_totp_code(enrolled.secret))
    assert r.status_code == 200, r.text
    client.cookies.clear()

    with time_machine.travel(datetime.now(UTC) + timedelta(minutes=2)):
        r = mfa_step(client, password_step(client), pyotp.TOTP(enrolled.secret).now())

    assert r.status_code == 200, r.text


@pytest.mark.usefixtures("alice")
def test_the_cleanup_deletes_ended_challenges(client: TestClient, db: Db) -> None:
    enrol_totp(client)
    password_step(client)
    password_step(client)
    db.execute(
        "UPDATE login_challenges SET expires_at = now() - interval '1 s' "
        "WHERE id = (SELECT id FROM login_challenges "
        "ORDER BY created_at, id LIMIT 1)"
    )

    run_task(client, cleanup_task)

    assert db.scalar("SELECT count(*) FROM login_challenges") == 1


@pytest.mark.usefixtures("alice")
class TestOvertakenLogin:
    """A change committed between the login's success and its session wins."""

    @pytest.mark.parametrize(
        "change",
        [
            "password_changed_at = now()",
            "is_active = false",
            "is_locked = true, locked_until = NULL",
        ],
        ids=["password_changed", "deactivated", "admin_locked"],
    )
    def test_the_login_gets_no_session(
        self,
        client: TestClient,
        db: Db,
        monkeypatch: pytest.MonkeyPatch,
        change: str,
    ) -> None:
        async def _change_meanwhile(*_args: object) -> None:
            # Runs after the login committed its success, before the session.
            db.execute(f"UPDATE users SET {change}")

        monkeypatch.setattr(
            "app.modules.auth.service.login.rehash_password_if_needed",
            _change_meanwhile,
        )

        r = login(client, username="alice")

        assert_problem(r, 401, "invalid_credentials")
        assert active_session_count(db, "alice") == 0
