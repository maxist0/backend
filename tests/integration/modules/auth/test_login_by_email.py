"""Signing in with the username or the account's email address.

The `username` field of `POST /auth/login` takes either; an address in any
case. Every audit event and log line of the login names the method
(`login_method`: `username` or `email`), never the name or the address. An
unknown address is refused exactly like an unknown username, and both ways
count towards the same account lock.
"""

import logging
from typing import Any

import pytest
from fastapi.testclient import TestClient

from tests.helpers import (
    MAXIMUM_LOGIN_ATTEMPTS,
    PASSWORD,
    CapturedEmails,
    Db,
    assert_problem,
    audit_events,
    audit_events_mentioning,
    enrol_totp,
    log_events,
    login,
    mfa_step,
    next_totp_code,
    register_ok,
    register_verified,
    wrong_totp_code,
)

ALICE_MAIL = "alice@example.com"
WRONG_PASSWORD = "WrongPass!1"


def _problem_without_request_id(body: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in body.items() if key != "request_id"}


@pytest.fixture
def alice(client: TestClient) -> None:
    """Alice, registered with `alice@example.com`, address not verified."""
    register_ok(client, username="alice")


@pytest.mark.usefixtures("alice")
class TestSignIn:
    @pytest.mark.parametrize(
        "name", [ALICE_MAIL, "Alice@Example.COM", "ALICE@EXAMPLE.COM"]
    )
    def test_the_address_signs_in_in_any_case(
        self, client: TestClient, name: str
    ) -> None:
        r = login(client, username=name)

        assert r.status_code == 200, r.text
        assert r.json()["user"]["username"] == "alice"

    def test_an_unverified_address_signs_in(self, client: TestClient, db: Db) -> None:
        assert db.scalar("SELECT is_email_verified FROM users") is False

        assert login(client, username=ALICE_MAIL).status_code == 200

    @pytest.mark.parametrize(
        ("name", "method"), [("alice", "username"), (ALICE_MAIL, "email")]
    )
    def test_the_success_is_audited_and_logged_with_the_method(
        self,
        client: TestClient,
        db: Db,
        caplog: pytest.LogCaptureFixture,
        name: str,
        method: str,
    ) -> None:
        caplog.set_level(logging.INFO)
        mentions = audit_events_mentioning(db, ALICE_MAIL)

        assert login(client, username=name).status_code == 200

        [event] = audit_events(db, "auth.login_success", "alice")
        assert event["details"] == {"login_method": method}
        [logged] = log_events(caplog, "auth.login_success")
        assert logged["login_method"] == method
        assert audit_events_mentioning(db, ALICE_MAIL) == mentions
        assert ALICE_MAIL not in caplog.text


class TestRefusals:
    @pytest.mark.usefixtures("alice")
    def test_a_wrong_password_by_address_is_audited_with_the_method(
        self, client: TestClient, db: Db, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.INFO)

        r = login(client, username=ALICE_MAIL, password=WRONG_PASSWORD)

        assert_problem(r, 401, "invalid_credentials")
        [event] = audit_events(db, "users.login_failed", "alice")
        assert event["details"] == {
            "context": "login",
            "attempts": 1,
            "reason": "wrong_password",
            "login_method": "email",
        }
        [logged] = log_events(caplog, "auth.login_failed")
        assert logged["login_method"] == "email"

    @pytest.mark.usefixtures("alice")
    def test_username_and_address_count_towards_one_lock(
        self, client: TestClient, db: Db
    ) -> None:
        for attempt in range(MAXIMUM_LOGIN_ATTEMPTS):
            name = "alice" if attempt % 2 else ALICE_MAIL
            login(client, username=name, password=WRONG_PASSWORD)

        assert len(audit_events(db, "users.account_locked", "alice")) == 1
        assert_problem(login(client, username=ALICE_MAIL), 401, "invalid_credentials")
        locked = audit_events(db, "users.login_failed", "alice")[-1]
        assert locked["details"]["reason"] == "account_locked"
        assert locked["details"]["login_method"] == "email"

    @pytest.mark.usefixtures("alice")
    def test_an_unknown_address_is_refused_like_an_unknown_username(
        self, client: TestClient, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.INFO)

        by_address = login(client, username="ghost@example.com")
        by_name = login(client, username="ghost")

        assert_problem(by_address, 401, "invalid_credentials")
        assert _problem_without_request_id(
            by_address.json()
        ) == _problem_without_request_id(by_name.json())
        assert set(by_address.headers) == set(by_name.headers)
        assert [
            event["login_method"]
            for event in log_events(caplog, "auth.login_attempt_unknown_user")
        ] == ["email", "username"]
        assert "ghost@example.com" not in caplog.text

    @pytest.mark.parametrize(
        "name", ["not a name", "no-domain@", "Alice <alice@example.com>"]
    )
    @pytest.mark.usefixtures("alice")
    def test_a_name_that_is_neither_names_no_account(
        self, client: TestClient, caplog: pytest.LogCaptureFixture, name: str
    ) -> None:
        caplog.set_level(logging.INFO)

        assert_problem(login(client, username=name), 401, "invalid_credentials")
        [logged] = log_events(caplog, "auth.login_attempt_unknown_user")
        assert logged["login_method"] == "invalid"


class TestWithMfa:
    def test_the_method_reaches_the_mfa_steps_audit_events(
        self, client: TestClient, db: Db, captured_emails: CapturedEmails
    ) -> None:
        register_verified(client, captured_emails)
        enrolled = enrol_totp(client)
        r = login(client, username="Alice@Example.com")
        assert r.status_code == 200, r.text
        challenge = r.json()
        assert challenge["mfa_required"] is True

        assert_problem(
            mfa_step(client, challenge, wrong_totp_code(enrolled.secret)),
            401,
            "invalid_mfa_code",
        )
        done = mfa_step(client, challenge, next_totp_code(enrolled.secret))

        assert done.status_code == 200, done.text
        verified = audit_events(db, "auth.login_password_verified", "alice")[-1]
        assert verified["details"] == {"login_method": "email"}
        wrong = audit_events(db, "users.login_failed", "alice")[-1]
        assert (wrong["details"]["reason"], wrong["details"]["login_method"]) == (
            "wrong_mfa_code",
            "email",
        )
        success = audit_events(db, "auth.login_success", "alice")[-1]
        assert success["details"] == {"mfa": "totp", "login_method": "email"}
        assert (
            db.scalar(
                "SELECT login_method FROM login_challenges "
                "WHERE consumed_at IS NOT NULL"
            )
            == "email"
        )
        assert PASSWORD not in str(success["details"])
