"""Why an email token is refused: `token_invalid`, `token_expired`, `token_used`.

`POST /auth/password/reset` and `POST /auth/email/verify` name only the
token's own redemption and expiry. Every other reason (unknown, another
purpose, replaced by a newer link, closed by another link's redemption, a
password change or an admin action) is `token_invalid`, so the answer
tells the holder nothing about the account. The redemption stays the only
gate; the code is read after it refused.
"""

import pytest
from fastapi.testclient import TestClient
from httpx2 import Response

from app.modules.auth.tasks import send_token_email_task
from tests.helpers import (
    CapturedEmails,
    Db,
    bearer,
    log_events,
    log_text,
    login_tokens,
    register_ok,
    request_reset,
    reset_password,
    run_parallel,
    run_task,
    verify_email,
)

ALICE = "alice@example.com"


def _assert_refused(response: Response, code: str) -> None:
    assert response.status_code == 400, response.text
    assert response.json()["code"] == code


def _expire(db: Db, purpose: str) -> None:
    db.execute(
        "UPDATE email_tokens SET expires_at = now() - interval '1 minute' "
        "WHERE purpose = :p",
        p=purpose,
    )


@pytest.fixture
def verify_token(client: TestClient, captured_emails: CapturedEmails) -> str:
    """Alice's verification link from her registration."""
    register_ok(client, username="alice")
    return captured_emails.latest_token(ALICE, "verify")


class TestPasswordReset:
    def test_an_unknown_token_is_invalid(self, client: TestClient) -> None:
        _assert_refused(reset_password(client, "x" * 43), "token_invalid")

    def test_a_verification_token_is_invalid_here(
        self, client: TestClient, verify_token: str, db: Db
    ) -> None:
        """Another purpose's token: its state is not revealed, even when used."""
        assert verify_email(client, verify_token).status_code == 204

        _assert_refused(reset_password(client, verify_token), "token_invalid")
        assert db.scalar("SELECT password_changed_at FROM users") is None

    @pytest.mark.usefixtures("verify_token")
    def test_an_expired_token(
        self, client: TestClient, captured_emails: CapturedEmails, db: Db
    ) -> None:
        token = request_reset(client, captured_emails)
        _expire(db, "reset_password")

        _assert_refused(reset_password(client, token), "token_expired")

    @pytest.mark.usefixtures("verify_token")
    def test_a_token_replaced_by_a_newer_request_is_invalid(
        self, client: TestClient, captured_emails: CapturedEmails
    ) -> None:
        older = request_reset(client, captured_emails)
        request_reset(client, captured_emails)

        _assert_refused(reset_password(client, older), "token_invalid")

    @pytest.mark.usefixtures("verify_token")
    def test_expiry_wins_over_a_closure(
        self, client: TestClient, captured_emails: CapturedEmails, db: Db
    ) -> None:
        """The holder can tell the expiry from the mail; the closure stays hidden."""
        older = request_reset(client, captured_emails)
        request_reset(client, captured_emails)
        _expire(db, "reset_password")

        _assert_refused(reset_password(client, older), "token_expired")

    @pytest.mark.usefixtures("verify_token")
    def test_use_wins_over_expiry(
        self, client: TestClient, captured_emails: CapturedEmails, db: Db
    ) -> None:
        token = request_reset(client, captured_emails)
        assert reset_password(client, token).status_code == 204
        _expire(db, "reset_password")

        _assert_refused(reset_password(client, token), "token_used")

    @pytest.mark.usefixtures("verify_token")
    def test_the_link_of_an_earlier_mail_of_a_rekeyed_token_is_invalid(
        self, client: TestClient, captured_emails: CapturedEmails, db: Db
    ) -> None:
        """Each mail run gives the token a new value; older links match nothing."""
        earlier = request_reset(client, captured_emails)
        token_id = str(
            db.scalar(
                "SELECT id FROM email_tokens WHERE purpose = :p", p="reset_password"
            )
        )
        run_task(client, send_token_email_task, token_id)
        latest = captured_emails.latest_token(ALICE, "reset")
        assert latest != earlier

        _assert_refused(reset_password(client, earlier), "token_invalid")
        assert reset_password(client, latest).status_code == 204

    @pytest.mark.parametrize(
        "block_sql",
        [
            "UPDATE users SET is_active = false",
            "UPDATE users SET is_locked = true, locked_until = NULL",
        ],
        ids=["inactive", "admin_locked"],
    )
    @pytest.mark.usefixtures("verify_token")
    def test_a_token_of_a_blocked_account_is_closed_and_changes_nothing(
        self,
        client: TestClient,
        captured_emails: CapturedEmails,
        db: Db,
        block_sql: str,
    ) -> None:
        """Blocked after the link was mailed: refused like a closed token."""
        token = request_reset(client, captured_emails)
        db.execute(block_sql + ", password_change_required = true")
        before = db.scalar("SELECT password_hash FROM password_credentials")

        _assert_refused(reset_password(client, token), "token_invalid")

        assert db.scalar("SELECT password_hash FROM password_credentials") == before
        assert db.scalar("SELECT password_changed_at FROM users") is None
        assert db.scalar("SELECT password_change_required FROM users") is True
        row = db.one(
            "SELECT used_at, invalidated_at FROM email_tokens "
            "WHERE purpose = 'reset_password'"
        )
        assert row["used_at"] is None
        assert row["invalidated_at"] is not None


class TestVerifyEmail:
    def test_an_unknown_token_is_invalid(self, client: TestClient) -> None:
        _assert_refused(verify_email(client, "x" * 43), "token_invalid")

    def test_a_reset_token_is_invalid_here(
        self,
        client: TestClient,
        captured_emails: CapturedEmails,
        verify_token: str,
        db: Db,
    ) -> None:
        assert verify_token
        reset = request_reset(client, captured_emails)

        _assert_refused(verify_email(client, reset), "token_invalid")
        assert (
            db.scalar(
                "SELECT used_at FROM email_tokens WHERE purpose = :p",
                p="reset_password",
            )
            is None
        )

    def test_a_second_redemption_is_used(
        self, client: TestClient, verify_token: str
    ) -> None:
        assert verify_email(client, verify_token).status_code == 204

        _assert_refused(verify_email(client, verify_token), "token_used")

    def test_an_expired_token(
        self, client: TestClient, verify_token: str, db: Db
    ) -> None:
        _expire(db, "verify_email")

        _assert_refused(verify_email(client, verify_token), "token_expired")

    def test_a_token_closed_by_a_sibling_redemption_is_invalid(
        self,
        client: TestClient,
        captured_emails: CapturedEmails,
        verify_token: str,
        db: Db,
    ) -> None:
        """Two open links of one purpose: redeeming one closes the other."""
        access = login_tokens(client, "alice").access
        resent = client.post("/api/v1/auth/email/verify/resend", headers=bearer(access))
        assert resent.status_code == 202
        newer = captured_emails.latest_token(ALICE, "verify")
        # As after two parallel requests: both links are open.
        db.execute("UPDATE email_tokens SET invalidated_at = NULL")

        assert verify_email(client, newer).status_code == 204

        _assert_refused(verify_email(client, verify_token), "token_invalid")

    def test_parallel_redemptions_one_wins_the_other_is_told_used(
        self, client: TestClient, verify_token: str
    ) -> None:
        responses = run_parallel(2, lambda _: verify_email(client, verify_token))

        statuses = sorted(r.status_code for r in responses)
        assert statuses == [204, 400]
        refused = next(r for r in responses if r.status_code == 400)
        assert refused.json()["code"] == "token_used"

    def test_a_refusal_is_logged_with_its_reason_and_no_token(
        self,
        client: TestClient,
        verify_token: str,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        assert verify_email(client, verify_token).status_code == 204

        verify_email(client, verify_token)

        events = log_events(caplog, "auth.email_token_refused")
        assert [e["reason"] for e in events] == ["used"]
        assert events[0]["user_id"]
        assert verify_token not in log_text(caplog)
