"""The login and session values are runtime settings: a change applies at once.

Owner decision of 2026-12-22 (ADR 0029): they moved from `Settings` to the
runtime settings of `users` and `auth`.
"""

from datetime import timedelta

import jwt
from fastapi.testclient import TestClient
from httpx2 import Response

from tests.helpers import (
    Db,
    audit_count,
    login,
    register_ok,
    set_runtime_setting,
)


def _claims(token: str) -> dict[str, int]:
    return jwt.decode(token, options={"verify_signature": False})


def _max_age(r: Response) -> int:
    for attribute in r.headers["set-cookie"].split(";")[1:]:
        key, _, value = attribute.strip().partition("=")
        if key.lower() == "max-age":
            return int(value)
    raise AssertionError("no Max-Age")


class TestLifetimes:
    def test_the_access_token_lifetime_follows_the_setting(
        self, client: TestClient, db: Db
    ) -> None:
        register_ok(client, username="alice")
        set_runtime_setting(client, db, "auth.access_token_expire_minutes", 5)

        r = login(client, username="alice")

        claims = _claims(r.json()["access_token"])
        assert claims["exp"] - claims["iat"] == 5 * 60

    def test_a_shorter_session_lifetime_cuts_the_refresh_token(
        self, client: TestClient, db: Db
    ) -> None:
        """No startup check any more: the family's end caps every token."""
        register_ok(client, username="alice")
        set_runtime_setting(client, db, "auth.session_max_lifetime_days", 1)

        r = login(client, username="alice")

        assert 86_400 - 5 <= _max_age(r) <= 86_400
        assert db.scalar("SELECT family_expires_at = expires_at FROM sessions LIMIT 1")


class TestLockout:
    def test_the_threshold_follows_the_setting(
        self, client: TestClient, db: Db
    ) -> None:
        register_ok(client, username="alice")
        set_runtime_setting(client, db, "users.login_max_attempts", 2)

        for _ in range(2):
            login(client, username="alice", password="wrong-password-1")

        assert audit_count(db, "users.account_locked", "alice") == 1
        assert login(client, username="alice").status_code == 401

    def test_a_threshold_lowered_below_the_count_still_records_the_lock(
        self, client: TestClient, db: Db
    ) -> None:
        """The failure that sets the lock records it, whatever the count is."""
        register_ok(client, username="alice")
        for _ in range(3):
            login(client, username="alice", password="wrong-password-1")
        set_runtime_setting(client, db, "users.login_max_attempts", 2)

        login(client, username="alice", password="wrong-password-1")
        login(client, username="alice", password="wrong-password-1")

        assert audit_count(db, "users.account_locked", "alice") == 1
        assert (
            db.scalar(
                "SELECT failed_login_attempts FROM users WHERE username = 'alice'"
            )
            == 4
        )

    def test_the_lock_time_follows_the_setting(
        self, client: TestClient, db: Db
    ) -> None:
        register_ok(client, username="alice")
        set_runtime_setting(client, db, "users.login_max_attempts", 1)
        set_runtime_setting(client, db, "users.login_lockout_seconds", 120)

        login(client, username="alice", password="wrong-password-1")

        row = db.one("SELECT locked_until - updated_at AS span FROM users")
        assert row["span"] == timedelta(seconds=120)
