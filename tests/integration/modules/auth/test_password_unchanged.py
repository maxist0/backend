"""A new password must differ from the current one, on every change and reset.

Otherwise a forced password change could be "done" without changing
anything. `PUT /users/me/password` compares after the current password is
verified (no second Argon2); `POST /auth/password/reset` verifies the new
password against the stored hash before it redeems the token. A refusal
changes nothing: the hash, the credential version and a pending forced
change stay, the reset token stays open, and the corrected attempt works.
"""

import pytest
from fastapi.testclient import TestClient

from tests.helpers import (
    NEW_PASSWORD,
    PASSWORD,
    CapturedEmails,
    Db,
    Tokens,
    audit_count,
    change_password,
    idempotency_rows,
    keyed,
    login_tokens,
    new_idempotency_key,
    register_ok,
    request_reset,
    reset_password,
)

RESET = "/api/v1/auth/password/reset"
MY_PASSWORD = "/api/v1/users/me/password"


@pytest.fixture
def alice(client: TestClient, captured_emails: CapturedEmails) -> Tokens:
    register_ok(client, username="alice")
    assert captured_emails.of_kind("verify")
    return login_tokens(client, "alice")


def _credential(db: Db) -> tuple[str, object, bool]:
    row = db.one(
        "SELECT pc.password_hash, u.password_changed_at, u.password_change_required "
        "FROM users u JOIN password_credentials pc ON pc.user_id = u.id"
    )
    return (
        row["password_hash"],
        row["password_changed_at"],
        row["password_change_required"],
    )


class TestPasswordChange:
    def test_the_current_password_is_refused_and_nothing_changes(
        self, client: TestClient, db: Db, alice: Tokens
    ) -> None:
        db.execute("UPDATE users SET password_change_required = true")
        before = _credential(db)

        r = change_password(client, alice.access, PASSWORD, PASSWORD)

        assert r.status_code == 400
        assert r.json()["code"] == "password_unchanged"
        assert _credential(db) == before
        assert db.scalar("SELECT failed_login_attempts FROM users") == 0
        assert audit_count(db, "users.password_changed", "alice") == 0

    def test_a_wrong_current_password_is_still_wrong_password(
        self, client: TestClient, alice: Tokens
    ) -> None:
        """The comparison runs only after the current password was verified."""
        r = change_password(client, alice.access, "Wrong-pass1", "Wrong-pass1")

        assert r.json()["code"] == "wrong_password"

    def test_the_refusal_keeps_no_key_so_the_corrected_retry_runs(
        self, client: TestClient, db: Db, alice: Tokens
    ) -> None:
        key = new_idempotency_key()
        auth = {"Authorization": f"Bearer {alice.access}"}

        refused = client.put(
            MY_PASSWORD,
            json={"current_password": PASSWORD, "new_password": PASSWORD},
            headers=keyed(key, auth),
        )
        assert refused.json()["code"] == "password_unchanged"
        assert idempotency_rows(db, key) == []

        corrected = client.put(
            MY_PASSWORD,
            json={"current_password": PASSWORD, "new_password": NEW_PASSWORD},
            headers=keyed(key, auth),
        )
        assert corrected.status_code == 204, corrected.text


class TestPasswordReset:
    @pytest.mark.usefixtures("alice")
    def test_the_current_password_is_refused_and_the_token_stays_open(
        self, client: TestClient, captured_emails: CapturedEmails, db: Db
    ) -> None:
        db.execute("UPDATE users SET password_change_required = true")
        token = request_reset(client, captured_emails)
        before = _credential(db)

        r = reset_password(client, token, PASSWORD)

        assert r.status_code == 400
        assert r.json()["code"] == "password_unchanged"
        assert _credential(db) == before
        assert (
            db.scalar(
                "SELECT count(*) FROM email_tokens WHERE purpose = 'reset_password' "
                "AND used_at IS NULL AND invalidated_at IS NULL"
            )
            == 1
        )
        assert db.scalar("SELECT count(*) FROM sessions WHERE NOT is_revoked") == 1
        # The corrected attempt with the same link works.
        assert reset_password(client, token, NEW_PASSWORD).status_code == 204
        assert db.scalar("SELECT password_change_required FROM users") is False

    @pytest.mark.usefixtures("alice")
    def test_with_a_key_the_refusal_replays_and_a_corrected_form_runs(
        self, client: TestClient, captured_emails: CapturedEmails
    ) -> None:
        """Refused after a commit, so stored; a changed form uses a new key."""
        token = request_reset(client, captured_emails)
        same = {"token": token, "new_password": PASSWORD}
        key = new_idempotency_key()

        first = client.post(RESET, json=same, headers=keyed(key))
        retry = client.post(RESET, json=same, headers=keyed(key))
        corrected = client.post(
            RESET,
            json={"token": token, "new_password": NEW_PASSWORD},
            headers=keyed(new_idempotency_key()),
        )

        assert first.json()["code"] == "password_unchanged"
        assert retry.headers["Idempotent-Replayed"] == "true"
        assert corrected.status_code == 204, corrected.text
