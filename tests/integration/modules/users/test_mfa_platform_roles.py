"""A platform role needs a second factor: removing MFA while one is held.

The holder cannot remove the last method (409 `platform_role_requires_mfa`);
an admin who removes every method of a lost device revokes the roles instead.
Granting needs the second factor too: `tests/integration/modules/permissions/`.
"""

import pytest
from fastapi.testclient import TestClient

from tests.helpers import (
    MFA_TOTP,
    CapturedEmails,
    Db,
    admin_login,
    assert_problem,
    audit_count,
    audit_events,
    bearer,
    enrol_totp,
    insert_platform_role,
    next_totp_code,
    register_verified,
    remove_totp,
    run_action,
    user_id_of,
)

MFA_REMOVED_BY_ADMIN = "mfa_removed_by_admin"


@pytest.fixture
def alice(client: TestClient, db: Db, captured_emails: CapturedEmails) -> str:
    """Alice, registered with a verified address. Returns her id."""
    register_verified(client, captured_emails)
    return user_id_of(db, "alice")


class TestRemovingTheLastMethod:
    @pytest.mark.parametrize(
        "starts", ["-1 hour", "1 hour"], ids=["active", "scheduled"]
    )
    def test_a_holder_cannot_remove_the_last_method(
        self,
        client: TestClient,
        db: Db,
        alice: str,
        captured_emails: CapturedEmails,
        starts: str,
    ) -> None:
        """A role that has not started yet counts: it would start without MFA."""
        enrolled = enrol_totp(client)
        insert_platform_role(db, alice, "admin", starts=starts)

        r = remove_totp(client, enrolled.access, next_totp_code(enrolled.secret))

        assert_problem(r, 409, "platform_role_requires_mfa")
        assert r.headers["content-type"] == "application/problem+json"
        assert r.json()["request_id"] == r.headers["X-Request-ID"]
        assert db.scalar("SELECT count(*) FROM mfa_methods") == 1
        assert db.scalar("SELECT count(*) FROM mfa_recovery_codes") == 10
        assert audit_count(db, "users.mfa_disabled", "alice") == 0
        assert not captured_emails.of_kind("mfa_disabled")

    def test_a_recovery_code_does_not_get_around_it(
        self, client: TestClient, db: Db, alice: str
    ) -> None:
        enrolled = enrol_totp(client)
        insert_platform_role(db, alice, "superadmin")

        r = remove_totp(
            client,
            enrolled.access,
            enrolled.recovery_codes[0],
            method="recovery_code",
        )

        assert_problem(r, 409, "platform_role_requires_mfa")
        assert db.scalar("SELECT count(*) FROM mfa_methods") == 1
        assert db.scalar("SELECT count(*) FROM mfa_recovery_codes") == 10

    def test_the_refusal_burns_neither_the_code_nor_the_lock_budget(
        self, client: TestClient, db: Db, alice: str
    ) -> None:
        """Once the role is revoked, the same code removes the method."""
        enrolled = enrol_totp(client)
        code = next_totp_code(enrolled.secret)
        insert_platform_role(db, alice, "admin")
        assert remove_totp(client, enrolled.access, code).status_code == 409
        assert db.scalar("SELECT failed_login_attempts FROM users") == 0

        db.execute("UPDATE platform_role_assignments SET revoked_at = now()")
        r = remove_totp(client, enrolled.access, code)

        assert r.status_code == 204, r.text
        assert db.scalar("SELECT count(*) FROM mfa_methods") == 0
        assert audit_count(db, "users.mfa_disabled", "alice") == 1

    @pytest.mark.parametrize(
        "shape",
        [("-2 hours", "-1 hour", False), ("-1 hour", None, True)],
        ids=["ended", "revoked"],
    )
    def test_a_role_that_is_over_does_not_block_the_removal(
        self,
        client: TestClient,
        db: Db,
        alice: str,
        shape: tuple[str, str | None, bool],
    ) -> None:
        starts, ends, revoked = shape
        enrolled = enrol_totp(client)
        insert_platform_role(
            db, alice, "admin", starts=starts, ends=ends, revoked=revoked
        )

        r = remove_totp(client, enrolled.access, next_totp_code(enrolled.secret))

        assert r.status_code == 204, r.text

    def test_the_role_of_someone_else_does_not_block_the_removal(
        self, client: TestClient, db: Db, captured_emails: CapturedEmails
    ) -> None:
        register_verified(client, captured_emails)
        enrolled = enrol_totp(client)
        register_verified(client, captured_emails, "bob")
        insert_platform_role(db, user_id_of(db, "bob"), "superadmin")

        r = remove_totp(client, enrolled.access, next_totp_code(enrolled.secret))

        assert r.status_code == 204, r.text

    def test_a_wrong_password_is_refused_as_before_for_a_holder(
        self, client: TestClient, db: Db, alice: str
    ) -> None:
        """The password is checked first: the role is not revealed to a guesser."""
        enrolled = enrol_totp(client)
        insert_platform_role(db, alice, "admin")

        r = client.request(
            "DELETE",
            MFA_TOTP,
            json={
                "current_password": "wrong",
                "method": "totp",
                "code": next_totp_code(enrolled.secret),
            },
            headers=bearer(enrolled.access),
        )

        assert_problem(r, 400, "wrong_password")


class TestAdminRemovesTheMethods:
    def test_the_platform_roles_are_revoked_with_the_methods(
        self, client: TestClient, db: Db, alice: str, captured_emails: CapturedEmails
    ) -> None:
        enrol_totp(client)
        register_verified(client, captured_emails, "bob")
        bob = user_id_of(db, "bob")
        active = insert_platform_role(db, alice, "admin")
        scheduled = insert_platform_role(db, alice, "superadmin", starts="1 day")
        ended = insert_platform_role(
            db, alice, "support", starts="-2 days", ends="-1 day"
        )
        others = insert_platform_role(db, bob, "admin")
        admin_login(client)

        r = run_action(client, "user", "remove-mfa", [alice])

        assert r.status_code == 303, r.text
        assert db.scalar("SELECT count(*) FROM mfa_methods") == 0
        rows = {
            str(row["id"]): row
            for row in db.rows(
                "SELECT id, revoked_at, revoked_by, revoke_reason, "
                "upper(valid) AS ends FROM platform_role_assignments"
            )
        }
        for assignment in (active, scheduled):
            row = rows[assignment]
            assert row["revoked_at"] is not None
            assert row["revoke_reason"] == MFA_REMOVED_BY_ADMIN
            assert row["revoked_by"] is None  # an admin session, not a person
        assert rows[ended]["revoked_at"] is None
        assert rows[others]["revoked_at"] is None
        assert (
            db.scalar(
                "SELECT count(*) FROM platform_role_assignments "
                "WHERE user_id = CAST(:u AS uuid) AND revoked_at IS NULL "
                "AND (upper_inf(valid) OR upper(valid) > now())",
                u=alice,
            )
            == 0
        )

    def test_each_revocation_and_the_count_are_audited(
        self, client: TestClient, db: Db, alice: str
    ) -> None:
        enrol_totp(client)
        active = insert_platform_role(db, alice, "admin")
        scheduled = insert_platform_role(db, alice, "superadmin", starts="1 day")
        admin_login(client)

        run_action(client, "user", "remove-mfa", [alice])

        revoked = audit_events(db, "core.platform_role_revoked", "alice")
        assert {e["details"]["assignment_id"] for e in revoked} == {active, scheduled}
        assert {e["actor_type"] for e in revoked} == {"admin"}
        [disabled] = audit_events(db, "users.mfa_disabled", "alice")
        assert disabled["details"]["revoked_platform_roles"] == 2
        assert disabled["details"]["reason"] == "admin"

    def test_an_account_without_a_role_reports_zero_and_revokes_nothing(
        self, client: TestClient, db: Db, alice: str
    ) -> None:
        enrol_totp(client)
        admin_login(client)

        run_action(client, "user", "remove-mfa", [alice])

        [disabled] = audit_events(db, "users.mfa_disabled", "alice")
        assert disabled["details"]["revoked_platform_roles"] == 0
        assert not audit_events(db, "core.platform_role_revoked")
        assert db.scalar("SELECT count(*) FROM mfa_methods") == 0
