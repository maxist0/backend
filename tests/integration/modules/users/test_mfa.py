"""MFA under `/users/me/mfa`: TOTP setup and removal, recovery codes, admin removal.

The sign-in with MFA is tested in `tests/integration/modules/auth/test_login_mfa.py`.
Codes come from pyotp with the secret the setup returns; a code is accepted
once per 30-second step.
"""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from httpx2 import Response

from app.modules.users.tasks import cleanup_task
from tests.helpers import (
    MFA,
    MFA_RECOVERY_CODES,
    MFA_TOTP,
    MFA_TOTP_CONFIRM,
    PASSWORD,
    CapturedEmails,
    Db,
    active_session_count,
    admin_login,
    assert_problem,
    audit_count,
    audit_events,
    bearer,
    enrol_totp,
    forge_access_token,
    jwt_secret,
    login,
    login_tokens,
    mfa_step,
    next_totp_code,
    password_step,
    refresh_with,
    register_ok,
    register_verified,
    run_action,
    run_task,
    user_id_of,
    wrong_totp_code,
)

ALICE_MAIL = "alice@example.com"


@pytest.fixture
def alice(client: TestClient, captured_emails: CapturedEmails) -> None:
    """Alice, registered with a verified address (notices go to verified ones)."""
    register_verified(client, captured_emails)


@pytest.mark.usefixtures("alice")
class TestSetup:
    def test_the_setup_answers_the_secret_and_stores_it_encrypted(
        self, client: TestClient, db: Db
    ) -> None:
        tokens = login_tokens(client, "alice")

        r = client.post(
            MFA_TOTP,
            json={"current_password": PASSWORD, "label": "Phone"},
            headers=bearer(tokens.access),
        )

        assert r.status_code == 201, r.text
        body = r.json()
        assert len(body["secret"]) == 32
        assert body["otpauth_uri"].startswith("otpauth://totp/api:alice?")
        assert f"secret={body['secret']}" in body["otpauth_uri"]
        row = db.one("SELECT * FROM mfa_methods")
        assert (row["id"], row["method"], row["label"], row["confirmed_at"]) == (
            uuid.UUID(body["method_id"]),
            "totp",
            "Phone",
            None,
        )
        assert row["secret_encrypted"].startswith("v1:")
        assert body["secret"] not in row["secret_encrypted"]

    def test_a_control_character_in_the_label_returns_422(
        self, client: TestClient, db: Db
    ) -> None:
        tokens = login_tokens(client, "alice")

        r = client.post(
            MFA_TOTP,
            json={"current_password": PASSWORD, "label": "Ph\x00one"},
            headers=bearer(tokens.access),
        )

        assert r.status_code == 422
        assert [e["field"] for e in r.json()["errors"]] == ["label"]
        assert db.scalar("SELECT count(*) FROM mfa_methods") == 0

    def test_an_unconfirmed_setup_changes_nothing_at_login(
        self, client: TestClient
    ) -> None:
        tokens = login_tokens(client, "alice")
        r = client.post(
            MFA_TOTP, json={"current_password": PASSWORD}, headers=bearer(tokens.access)
        )
        assert r.status_code == 201, r.text

        r = login(client, username="alice")

        assert r.status_code == 200, r.text
        assert r.json()["mfa_required"] is False
        assert "access_token" in r.json()

    def test_the_setup_needs_the_current_password(
        self, client: TestClient, db: Db
    ) -> None:
        tokens = login_tokens(client, "alice")

        r = client.post(
            MFA_TOTP, json={"current_password": "wrong"}, headers=bearer(tokens.access)
        )

        assert_problem(r, 400, "wrong_password")
        assert db.scalar("SELECT count(*) FROM mfa_methods") == 0

    def test_a_wrong_code_keeps_the_setup_pending(
        self, client: TestClient, db: Db
    ) -> None:
        tokens = login_tokens(client, "alice")
        secret = client.post(
            MFA_TOTP, json={"current_password": PASSWORD}, headers=bearer(tokens.access)
        ).json()["secret"]

        r = client.post(
            MFA_TOTP_CONFIRM,
            json={"code": wrong_totp_code(secret)},
            headers=bearer(tokens.access),
        )

        assert_problem(r, 400, "wrong_mfa_code")
        assert db.scalar("SELECT confirmed_at FROM mfa_methods") is None

    def test_a_confirmation_without_setup_is_refused(self, client: TestClient) -> None:
        tokens = login_tokens(client, "alice")

        r = client.post(
            MFA_TOTP_CONFIRM, json={"code": "123456"}, headers=bearer(tokens.access)
        )

        assert_problem(r, 400, "no_pending_mfa_method")

    def test_the_confirmation_turns_it_on_and_signs_out_other_devices(
        self, client: TestClient, db: Db, captured_emails: CapturedEmails
    ) -> None:
        other_device = login_tokens(client, "alice")

        enrolled = enrol_totp(client)

        assert len(enrolled.recovery_codes) == 10
        assert refresh_with(client, other_device.refresh)[0].status_code == 401
        assert refresh_with(client, enrolled.refresh)[0].status_code == 200
        assert audit_count(db, "users.mfa_enabled", "alice") == 1
        [notice] = captured_emails.of_kind("mfa_enabled")
        assert notice.to == ALICE_MAIL
        hashes = {
            r["code_hash"] for r in db.rows("SELECT code_hash FROM mfa_recovery_codes")
        }
        assert len(hashes) == 10
        assert not hashes & set(enrolled.recovery_codes)

    def test_a_second_setup_is_a_conflict(self, client: TestClient) -> None:
        enrolled = enrol_totp(client)

        r = client.post(
            MFA_TOTP,
            json={"current_password": PASSWORD},
            headers=bearer(enrolled.access),
        )

        assert_problem(r, 409, "mfa_method_exists")

    def test_the_overview_shows_the_methods_and_what_can_be_added(
        self, client: TestClient
    ) -> None:
        tokens = login_tokens(client, "alice")
        before = client.get(MFA, headers=bearer(tokens.access)).json()

        enrolled = enrol_totp(client)
        after = client.get(MFA, headers=bearer(enrolled.access)).json()

        assert before == {
            "methods": [],
            "recovery_codes_remaining": 0,
            "enrollable_methods": ["totp"],
        }
        [method] = after["methods"]
        assert method["method"] == "totp"
        assert after["recovery_codes_remaining"] == 10
        assert after["enrollable_methods"] == []


def _remove(client: TestClient, access: str, code: str, **body: str) -> Response:
    payload = {"current_password": PASSWORD, "method": "totp", "code": code, **body}
    return client.request("DELETE", MFA_TOTP, json=payload, headers=bearer(access))


def _regenerate(client: TestClient, access: str, code: str) -> Response:
    return client.post(
        MFA_RECOVERY_CODES,
        json={"current_password": PASSWORD, "method": "totp", "code": code},
        headers=bearer(access),
    )


@pytest.mark.usefixtures("alice")
class TestRemoval:
    def test_removing_the_last_method_restores_the_password_login(
        self, client: TestClient, db: Db, captured_emails: CapturedEmails
    ) -> None:
        enrolled = enrol_totp(client)

        r = _remove(client, enrolled.access, next_totp_code(enrolled.secret))

        assert r.status_code == 204, r.text
        assert db.scalar("SELECT count(*) FROM mfa_methods") == 0
        assert db.scalar("SELECT count(*) FROM mfa_recovery_codes") == 0
        assert login(client, username="alice").json()["mfa_required"] is False
        assert audit_count(db, "users.mfa_disabled", "alice") == 1
        assert [m.to for m in captured_emails.of_kind("mfa_disabled")] == [ALICE_MAIL]

    def test_a_recovery_code_also_proves_the_removal(self, client: TestClient) -> None:
        enrolled = enrol_totp(client)

        r = _remove(
            client,
            enrolled.access,
            enrolled.recovery_codes[0],
            method="recovery_code",
        )

        assert r.status_code == 204, r.text

    def test_a_wrong_code_is_refused_and_counted(
        self, client: TestClient, db: Db
    ) -> None:
        enrolled = enrol_totp(client)

        r = _remove(client, enrolled.access, wrong_totp_code(enrolled.secret))

        assert_problem(r, 400, "wrong_mfa_code")
        assert db.scalar("SELECT count(*) FROM mfa_methods") == 1
        assert db.scalar("SELECT failed_login_attempts FROM users") == 1

    def test_a_wrong_password_is_refused(self, client: TestClient, db: Db) -> None:
        enrolled = enrol_totp(client)

        r = _remove(
            client,
            enrolled.access,
            next_totp_code(enrolled.secret),
            current_password="wrong",
        )

        assert_problem(r, 400, "wrong_password")
        assert db.scalar("SELECT count(*) FROM mfa_methods") == 1

    def test_without_totp_there_is_nothing_to_remove(self, client: TestClient) -> None:
        tokens = login_tokens(client, "alice")

        r = _remove(client, tokens.access, "123456")

        assert_problem(r, 404, "mfa_method_not_found")


@pytest.mark.usefixtures("alice")
class TestRecoveryCodes:
    def test_new_codes_replace_the_old_ones(self, client: TestClient) -> None:
        enrolled = enrol_totp(client)

        r = _regenerate(client, enrolled.access, next_totp_code(enrolled.secret))

        assert r.status_code == 200, r.text
        new_codes = r.json()["recovery_codes"]
        assert len(new_codes) == 10
        old = mfa_step(
            client, password_step(client), enrolled.recovery_codes[1], "recovery_code"
        )
        assert_problem(old, 401, "invalid_mfa_code")
        new = mfa_step(client, password_step(client), new_codes[0], "recovery_code")
        assert new.status_code == 200, new.text

    def test_without_mfa_there_is_nothing_to_renew(self, client: TestClient) -> None:
        tokens = login_tokens(client, "alice")

        r = _regenerate(client, tokens.access, "123456")

        assert_problem(r, 400, "mfa_not_enabled")


@pytest.mark.usefixtures("alice")
class TestGuessBudget:
    """A known password must not buy more code guesses than the lock allows."""

    def test_a_right_code_resets_the_counter(self, client: TestClient, db: Db) -> None:
        enrolled = enrol_totp(client)
        r = mfa_step(client, password_step(client), wrong_totp_code(enrolled.secret))
        assert_problem(r, 401, "invalid_mfa_code")

        r = _regenerate(client, enrolled.access, next_totp_code(enrolled.secret))

        assert r.status_code == 200, r.text
        assert db.scalar("SELECT failed_login_attempts FROM users") == 0


ROUTES = [
    ("GET", MFA, None),
    ("POST", MFA_TOTP, {"current_password": PASSWORD}),
    ("POST", MFA_TOTP_CONFIRM, {"code": "123456"}),
    (
        "DELETE",
        MFA_TOTP,
        {"current_password": PASSWORD, "method": "totp", "code": "123456"},
    ),
    (
        "POST",
        MFA_RECOVERY_CODES,
        {"current_password": PASSWORD, "method": "totp", "code": "123456"},
    ),
]


@pytest.mark.usefixtures("alice")
class TestAccess:
    @pytest.mark.parametrize(("method", "path", "body"), ROUTES)
    def test_no_token_is_refused(
        self, client: TestClient, method: str, path: str, body: dict[str, str] | None
    ) -> None:
        r = client.request(method, path, json=body)

        assert r.status_code == 401, r.text

    @pytest.mark.parametrize(("method", "path", "body"), ROUTES)
    def test_an_expired_token_is_refused(
        self,
        client: TestClient,
        db: Db,
        method: str,
        path: str,
        body: dict[str, str] | None,
    ) -> None:
        past = datetime.now(UTC) - timedelta(hours=1)
        token = forge_access_token(
            user_id_of(db, "alice"),
            secret=jwt_secret(),
            iat=past,
            nbf=past,
            exp=past + timedelta(minutes=5),
        )

        r = client.request(method, path, json=body, headers=bearer(token))

        assert r.status_code == 401, r.text


@pytest.mark.usefixtures("alice")
class TestAdminAction:
    def test_the_admin_removes_every_method_and_ends_the_sessions(
        self, client: TestClient, db: Db, captured_emails: CapturedEmails
    ) -> None:
        enrol_totp(client)
        user_id = user_id_of(db, "alice")
        admin_login(client)

        r = run_action(client, "user", "remove-mfa", [user_id])

        assert r.status_code == 303, r.text
        assert db.scalar("SELECT count(*) FROM mfa_methods") == 0
        assert db.scalar("SELECT count(*) FROM mfa_recovery_codes") == 0
        assert active_session_count(db, "alice") == 0
        [event] = audit_events(db, "users.mfa_disabled", "alice")
        assert event["actor_type"] == "admin"
        assert event["details"]["reason"] == "admin"
        assert captured_emails.of_kind("mfa_disabled")
        assert login(client, username="alice").json()["mfa_required"] is False


@pytest.mark.usefixtures("alice")
def test_the_cleanup_deletes_stale_setups(client: TestClient, db: Db) -> None:
    enrol_totp(client)
    register_ok(client, username="bob")
    bob = login_tokens(client, "bob")
    client.post(
        MFA_TOTP, json={"current_password": PASSWORD}, headers=bearer(bob.access)
    )
    db.execute(
        "UPDATE mfa_methods SET created_at = now() - interval '2 days' "
        "WHERE confirmed_at IS NULL"
    )

    run_task(client, cleanup_task)

    assert db.rows("SELECT confirmed_at FROM mfa_methods")[0]["confirmed_at"]
    assert db.scalar("SELECT count(*) FROM mfa_methods") == 1
