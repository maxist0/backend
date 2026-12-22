"""Expiry of every time-limited credential.

Two clocks, two mechanisms (do not mix them up):

* PYTHON clock (`datetime.now`/`time.time`): JWT `exp`/`iat`, the
  `expires_at` values the service WRITES (`utcnow() + delta`) and the timed
  lock check (`lock_is_active`). `time_machine.travel` controls these.
* DATABASE clock (`now()` inside SQL): the refresh rotation gate
  (`expires_at > now()`) and email-token redemption. time-machine cannot move
  it, so these checks are exercised by rewriting `expires_at` relative to the
  database's own `now()` through the `db` fixture, on both sides of the
  boundary.

Every test says which mechanism it uses. Frozen time (`tick=False`) makes the
arithmetic exact; destinations are whole seconds because JWT claims are.
"""

from datetime import UTC, datetime, timedelta

import jwt
import pytest
import time_machine
from fastapi.testclient import TestClient
from sqlalchemy import RowMapping
from sqlalchemy.exc import IntegrityError

from app.core import constraint_name
from tests.helpers import (
    LOGIN_LOCKOUT_SECONDS,
    MAXIMUM_LOGIN_ATTEMPTS,
    PASSWORD,
    CapturedEmails,
    Db,
    audit_count,
    audit_events,
    bearer,
    change_email,
    declared_default,
    login,
    login_tokens,
    refresh_with,
    register_ok,
    request_reset,
    reset_password,
    verify_email,
)

RESET_TOKEN_LIFETIME = timedelta(hours=1)
VERIFY_TOKEN_LIFETIME = timedelta(hours=24)
SECOND = timedelta(seconds=1)


def _frozen_now() -> datetime:
    """Real "now" cut to whole seconds, as a travel destination."""
    return datetime.now(UTC).replace(microsecond=0)


def _travel(destination: datetime) -> time_machine.travel:
    return time_machine.travel(destination, tick=False)


def _int_default(name: str) -> int:
    value = declared_default(name)
    assert type(value) is int
    return value


def _access_lifetime() -> timedelta:
    return timedelta(minutes=_int_default("auth.access_token_expire_minutes"))


def _refresh_lifetime() -> timedelta:
    return timedelta(days=_int_default("auth.refresh_token_expire_days"))


def _family_lifetime() -> timedelta:
    return timedelta(days=_int_default("auth.session_max_lifetime_days"))


class TestAccessTokenExpiry:
    """Access token (15 minutes) - Python clock, time-machine."""

    @pytest.mark.usefixtures("captured_emails")
    def test_exp_claim_is_issue_time_plus_lifetime(self, client: TestClient) -> None:
        register_ok(client, username="alice")
        start = _frozen_now()

        with _travel(start):
            access = login_tokens(client, "alice").access

        claims = jwt.decode(access, options={"verify_signature": False})
        assert claims["iat"] == int(start.timestamp())
        assert claims["exp"] == int((start + _access_lifetime()).timestamp())

    @pytest.mark.usefixtures("captured_emails")
    def test_token_is_accepted_until_the_last_second_of_its_lifetime(
        self, client: TestClient
    ) -> None:
        register_ok(client, username="alice")
        start = _frozen_now()
        with _travel(start):
            access = login_tokens(client, "alice").access

        with _travel(start + _access_lifetime() - SECOND):
            r = client.get("/api/v1/users/me", headers=bearer(access))

        assert r.status_code == 200

    @pytest.mark.usefixtures("captured_emails")
    def test_token_is_rejected_after_its_lifetime(self, client: TestClient) -> None:
        register_ok(client, username="alice")
        start = _frozen_now()
        with _travel(start):
            access = login_tokens(client, "alice").access

        with _travel(start + _access_lifetime() + SECOND):
            r = client.get("/api/v1/users/me", headers=bearer(access))
            garbage = client.get("/api/v1/users/me", headers=bearer("not.a.jwt"))

        assert r.status_code == 401
        # An expired token is indistinguishable from an invalid one.
        assert (r.json()["code"], r.json()["detail"]) == (
            garbage.json()["code"],
            garbage.json()["detail"],
        )

    @pytest.mark.usefixtures("captured_emails")
    def test_refresh_after_access_expiry_issues_a_working_token(
        self, client: TestClient
    ) -> None:
        """The access token expires, the 30-day refresh session does not."""
        register_ok(client, username="alice")
        start = _frozen_now()
        with _travel(start):
            tokens = login_tokens(client, "alice")

        later = start + _access_lifetime() + timedelta(minutes=1)
        with _travel(later):
            assert (
                client.get(
                    "/api/v1/users/me", headers=bearer(tokens.access)
                ).status_code
                == 401
            )
            r, renewed = refresh_with(client, tokens.refresh)
            assert r.status_code == 200
            assert renewed is not None
            assert (
                client.get(
                    "/api/v1/users/me", headers=bearer(renewed.access)
                ).status_code
                == 200
            )

        claims = jwt.decode(renewed.access, options={"verify_signature": False})
        assert claims["iat"] == int(later.timestamp())


class TestRefreshSessionLifetime:
    """Refresh session (REFRESH_TOKEN_EXPIRE_DAYS)."""

    @pytest.mark.usefixtures("captured_emails")
    def test_new_session_expires_after_the_configured_days(
        self, client: TestClient, db: Db
    ) -> None:
        """Python clock (time-machine): the value the service writes."""
        register_ok(client, username="alice")
        start = _frozen_now()

        with _travel(start):
            login_tokens(client, "alice")

        assert db.scalar("SELECT expires_at FROM sessions") == (
            start + _refresh_lifetime()
        )

    @pytest.mark.usefixtures("captured_emails")
    def test_rotation_grants_the_successor_a_full_new_lifetime(
        self, client: TestClient, db: Db
    ) -> None:
        """The lifetime slides while the family end is further away.

        Python clock (time-machine) for the written value; the rotation gate
        itself runs on the database clock and the old session is still valid
        there.
        """
        register_ok(client, username="alice")
        start = _frozen_now()
        with _travel(start):
            tokens = login_tokens(client, "alice")

        later = start + timedelta(days=10)
        with _travel(later):
            r, _ = refresh_with(client, tokens.refresh)
        assert r.status_code == 200

        newest = db.scalar("SELECT max(expires_at) FROM sessions WHERE NOT is_revoked")
        assert newest == later + _refresh_lifetime()

    @pytest.mark.usefixtures("captured_emails")
    def test_login_sets_the_family_end_after_the_maximum_lifetime(
        self, client: TestClient, db: Db
    ) -> None:
        """Python clock (time-machine): the value the service writes."""
        register_ok(client, username="alice")
        start = _frozen_now()

        with _travel(start):
            login_tokens(client, "alice")

        assert db.scalar("SELECT family_expires_at FROM sessions") == (
            start + _family_lifetime()
        )

    @pytest.mark.usefixtures("captured_emails")
    def test_rotation_keeps_the_family_end(self, client: TestClient, db: Db) -> None:
        """Python clock (time-machine): a later rotation copies the end unchanged."""
        register_ok(client, username="alice")
        start = _frozen_now()
        with _travel(start):
            tokens = login_tokens(client, "alice")

        with _travel(start + timedelta(days=10)):
            r, _ = refresh_with(client, tokens.refresh)
        assert r.status_code == 200

        ends = db.rows("SELECT DISTINCT family_expires_at AS end FROM sessions")
        assert [row["end"] for row in ends] == [start + _family_lifetime()]

    @pytest.mark.usefixtures("captured_emails")
    def test_rotation_near_the_family_end_caps_the_successor(
        self, client: TestClient, db: Db
    ) -> None:
        """Python clock (time-machine): the successor ends with its family.

        The rotation gate runs on the database clock, where the old session
        is still valid.
        """
        register_ok(client, username="alice")
        start = _frozen_now()
        with _travel(start):
            tokens = login_tokens(client, "alice")

        near_end = start + _family_lifetime() - timedelta(days=1)
        with _travel(near_end):
            r, _ = refresh_with(client, tokens.refresh)
        assert r.status_code == 200

        newest = db.scalar("SELECT expires_at FROM sessions WHERE NOT is_revoked")
        assert newest == start + _family_lifetime()

    @pytest.mark.usefixtures("captured_emails")
    def test_access_token_ends_with_its_family(self, client: TestClient) -> None:
        """Python clock (time-machine): `exp` and `expires_in` stop at the end.

        Five minutes before the family end a refresh still succeeds (the gate
        runs on the database clock), but the new access token must not
        outlive the family.
        """
        register_ok(client, username="alice")
        start = _frozen_now()
        with _travel(start):
            tokens = login_tokens(client, "alice")
        family_end = start + _family_lifetime()
        remaining = timedelta(minutes=5)
        assert remaining < _access_lifetime()

        with _travel(family_end - remaining):
            r, renewed = refresh_with(client, tokens.refresh)

        assert r.status_code == 200
        assert renewed is not None
        assert r.json()["expires_in"] == int(remaining.total_seconds())
        claims = jwt.decode(renewed.access, options={"verify_signature": False})
        assert claims["exp"] == int(family_end.timestamp())

    @pytest.mark.usefixtures("captured_emails")
    def test_access_token_keeps_its_full_lifetime_far_from_the_family_end(
        self, client: TestClient
    ) -> None:
        """Control for the cap above: login and an early refresh are not cut."""
        register_ok(client, username="alice")
        r = login(client, username="alice")
        client.cookies.clear()

        assert r.json()["expires_in"] == int(_access_lifetime().total_seconds())

    @pytest.mark.usefixtures("captured_emails")
    def test_refresh_after_the_family_end_is_refused(
        self, client: TestClient, db: Db
    ) -> None:
        """Database clock (SQL rewrite): no rotation outlives its family."""
        register_ok(client, username="alice")
        tokens = login_tokens(client, "alice")
        db.execute(
            "UPDATE sessions SET family_expires_at = now() + interval '1 minute', "
            "expires_at = now() + interval '1 minute'"
        )
        r, renewed = refresh_with(client, tokens.refresh)
        assert r.status_code == 200
        assert renewed is not None
        assert db.scalar(
            "SELECT expires_at = family_expires_at FROM sessions WHERE NOT is_revoked"
        )

        db.execute(
            "UPDATE sessions SET family_expires_at = now() - interval '1 second', "
            "expires_at = least(expires_at, now() - interval '1 second')"
        )
        r, again = refresh_with(client, renewed.refresh)

        assert r.status_code == 401
        assert r.json()["code"] == "invalid_refresh_token"
        assert again is None
        assert db.scalar("SELECT count(*) FROM sessions WHERE NOT is_revoked") == 1

    def test_a_session_cannot_outlive_its_family(self, db: Db) -> None:
        """The database refuses a row whose expiry lies after its family end."""
        db.execute(
            "INSERT INTO users (id, username, email, is_active, is_email_verified, "
            "is_locked, failed_login_attempts) VALUES "
            "(gen_random_uuid(), 'alice', 'alice@example.com', true, false, false, 0)"
        )
        with pytest.raises(IntegrityError) as excinfo:
            db.execute(
                "INSERT INTO sessions (id, user_id, token_hash, family_id, "
                "is_revoked, expires_at, family_expires_at) SELECT "
                "gen_random_uuid(), id, 'h', gen_random_uuid(), false, "
                "now() + interval '2 days', now() + interval '1 day' FROM users"
            )
        assert constraint_name(excinfo.value) == "ck_sessions_expires_within_family"

    @pytest.mark.usefixtures("captured_emails")
    def test_session_is_refreshable_while_the_database_says_it_is_valid(
        self, client: TestClient, db: Db
    ) -> None:
        """Database clock (SQL rewrite): just inside the boundary."""
        register_ok(client, username="alice")
        tokens = login_tokens(client, "alice")
        db.execute("UPDATE sessions SET expires_at = now() + interval '1 minute'")

        r, renewed = refresh_with(client, tokens.refresh)

        assert r.status_code == 200
        assert renewed is not None

    @pytest.mark.usefixtures("captured_emails")
    def test_session_past_its_expiry_is_refused_and_not_rotated(
        self, client: TestClient, db: Db
    ) -> None:
        """Database clock (SQL rewrite): just outside the boundary."""
        register_ok(client, username="alice")
        tokens = login_tokens(client, "alice")
        db.execute("UPDATE sessions SET expires_at = now() - interval '1 second'")

        r, renewed = refresh_with(client, tokens.refresh)

        assert r.status_code == 401
        assert renewed is None
        row = db.one("SELECT is_revoked, revoke_reason FROM sessions")
        assert row["is_revoked"] is False  # expired, not "rotated": no reuse signal
        assert row["revoke_reason"] is None


def _token_row(db: Db, purpose: str) -> RowMapping:
    return db.one(
        "SELECT expires_at, used_at FROM email_tokens "
        "WHERE lower(purpose::text) = :p AND invalidated_at IS NULL",
        p=purpose,
    )


class TestResetTokenLifetime:
    def test_token_expires_one_hour_after_the_request(
        self, client: TestClient, captured_emails: CapturedEmails, db: Db
    ) -> None:
        """Python clock (time-machine): the value the service writes."""
        register_ok(client, username="alice")
        start = _frozen_now()

        with _travel(start):
            request_reset(client, captured_emails)

        assert _token_row(db, "reset_password")["expires_at"] == (
            start + RESET_TOKEN_LIFETIME
        )

    def test_token_is_redeemable_while_the_database_says_it_is_valid(
        self, client: TestClient, captured_emails: CapturedEmails, db: Db
    ) -> None:
        """Database clock (SQL rewrite): just inside the boundary."""
        register_ok(client, username="alice")
        token = request_reset(client, captured_emails)
        db.execute("UPDATE email_tokens SET expires_at = now() + interval '1 minute'")

        assert reset_password(client, token).status_code == 204

    def test_expired_token_is_refused_and_changes_nothing(
        self, client: TestClient, captured_emails: CapturedEmails, db: Db
    ) -> None:
        """Database clock (SQL rewrite): just outside the boundary."""
        register_ok(client, username="alice")
        token = request_reset(client, captured_emails)
        db.execute("UPDATE email_tokens SET expires_at = now() - interval '1 second'")

        r = reset_password(client, token)

        assert r.status_code == 400
        assert _token_row(db, "reset_password")["used_at"] is None
        assert login(client, username="alice", password=PASSWORD).status_code == 200
        assert (
            login(client, username="alice", password="NewPassword456!").status_code
            == 401
        )


class TestVerifyTokenLifetime:
    @pytest.mark.usefixtures("captured_emails")
    def test_registration_token_expires_24_hours_after_registration(
        self, client: TestClient, db: Db
    ) -> None:
        """Python clock (time-machine): the value the service writes."""
        start = _frozen_now()

        with _travel(start):
            register_ok(client, username="alice")

        assert _token_row(db, "verify_email")["expires_at"] == (
            start + VERIFY_TOKEN_LIFETIME
        )

    @pytest.mark.usefixtures("captured_emails")
    def test_resent_token_expires_24_hours_after_the_resend(
        self, client: TestClient, db: Db
    ) -> None:
        """Python clock (time-machine): the resend path has its own constant."""
        register_ok(client, username="alice")
        access = login_tokens(client, "alice").access
        start = _frozen_now()

        with _travel(start):
            r = client.post("/api/v1/auth/email/verify/resend", headers=bearer(access))
        assert r.status_code == 202

        assert _token_row(db, "verify_email")["expires_at"] == (
            start + VERIFY_TOKEN_LIFETIME
        )

    def test_token_is_redeemable_while_the_database_says_it_is_valid(
        self, client: TestClient, captured_emails: CapturedEmails, db: Db
    ) -> None:
        """Database clock (SQL rewrite): just inside the boundary."""
        register_ok(client, username="alice")
        token = captured_emails.latest_token("alice@example.com", "verify")
        db.execute("UPDATE email_tokens SET expires_at = now() + interval '1 minute'")

        assert verify_email(client, token).status_code == 204

    def test_expired_token_is_refused_and_the_account_stays_unverified(
        self, client: TestClient, captured_emails: CapturedEmails, db: Db
    ) -> None:
        """Database clock (SQL rewrite): just outside the boundary."""
        register_ok(client, username="alice")
        token = captured_emails.latest_token("alice@example.com", "verify")
        db.execute("UPDATE email_tokens SET expires_at = now() - interval '1 second'")

        r = verify_email(client, token)

        assert r.status_code == 400
        assert _token_row(db, "verify_email")["used_at"] is None
        assert db.scalar("SELECT is_email_verified FROM users") is False


class TestEmailChangeTokenLifetime:
    def _request_change(
        self, client: TestClient, captured_emails: CapturedEmails
    ) -> str:
        access = login_tokens(client, "alice").access
        r = change_email(client, access, "new@example.com")
        assert r.status_code == 202, r.text
        return captured_emails.latest_token("new@example.com", "change_email")

    def test_token_expires_24_hours_after_the_request(
        self, client: TestClient, captured_emails: CapturedEmails, db: Db
    ) -> None:
        """Python clock (time-machine): the value the service writes."""
        register_ok(client, username="alice")
        start = _frozen_now()

        with _travel(start):
            self._request_change(client, captured_emails)

        assert _token_row(db, "change_email")["expires_at"] == (
            start + VERIFY_TOKEN_LIFETIME
        )

    def test_expired_token_is_refused_and_the_address_stays(
        self, client: TestClient, captured_emails: CapturedEmails, db: Db
    ) -> None:
        """Database clock (SQL rewrite): just outside the boundary."""
        register_ok(client, username="alice")
        token = self._request_change(client, captured_emails)
        db.execute(
            "UPDATE email_tokens SET expires_at = now() - interval '1 second' "
            "WHERE purpose::text = 'change_email'"
        )

        r = verify_email(client, token)

        assert r.status_code == 400
        assert _token_row(db, "change_email")["used_at"] is None
        assert db.scalar("SELECT email FROM users") == "alice@example.com"


def _lock_alice(client: TestClient, db: Db) -> datetime:
    """Fail MAXIMUM_LOGIN_ATTEMPTS times; return the committed `locked_until`.

    The destination for time travel comes from the database value, not from the
    host clock: a Docker host and its Postgres container can disagree by
    seconds.
    """
    for _ in range(MAXIMUM_LOGIN_ATTEMPTS):
        login(client, username="alice", password="WrongPassword1!")
    row = db.one("SELECT is_locked, locked_until FROM users")
    assert row["is_locked"] is True
    locked_until: datetime = row["locked_until"]
    return locked_until


class TestTimedLockEnd:
    @pytest.mark.usefixtures("captured_emails")
    def test_lock_lasts_the_configured_window(self, client: TestClient, db: Db) -> None:
        """Database clock at write time: locked_until = lock time + window."""
        register_ok(client, username="alice")
        _lock_alice(client, db)

        row = db.one("SELECT locked_until - updated_at AS span FROM users")

        assert row["span"] == timedelta(seconds=LOGIN_LOCKOUT_SECONDS)

    @pytest.mark.usefixtures("captured_emails")
    def test_login_is_refused_until_the_last_second_of_the_lock(
        self, client: TestClient, db: Db
    ) -> None:
        register_ok(client, username="alice")
        locked_until = _lock_alice(client, db)

        with _travel(locked_until - SECOND):
            r = login(client, username="alice", password=PASSWORD)

        assert r.status_code == 401
        assert r.json()["code"] == "invalid_credentials"
        last = audit_events(db, "users.login_failed", "alice")[-1]
        assert last["details"]["reason"] == "account_locked"
        assert db.scalar("SELECT is_locked FROM users") is True

    @pytest.mark.usefixtures("captured_emails")
    def test_login_works_again_after_the_lock_ended_and_is_audited(
        self, client: TestClient, db: Db
    ) -> None:
        register_ok(client, username="alice")
        locked_until = _lock_alice(client, db)

        with _travel(locked_until + SECOND):
            r = login(client, username="alice", password=PASSWORD)

        assert r.status_code == 200
        row = db.one("SELECT is_locked, locked_until, failed_login_attempts FROM users")
        assert row["is_locked"] is False
        assert row["locked_until"] is None
        assert row["failed_login_attempts"] == 0
        assert audit_count(db, "users.account_unlocked", "alice") == 1

    @pytest.mark.usefixtures("captured_emails")
    def test_failure_counter_restarts_after_the_lock_ended(
        self, client: TestClient, db: Db
    ) -> None:
        """One wrong guess after the lock must not re-lock immediately."""
        register_ok(client, username="alice")
        locked_until = _lock_alice(client, db)

        with _travel(locked_until + SECOND):
            r = login(client, username="alice", password="WrongPassword1!")

        assert r.status_code == 401
        row = db.one("SELECT is_locked, failed_login_attempts FROM users")
        assert row["is_locked"] is False
        assert row["failed_login_attempts"] == 1
