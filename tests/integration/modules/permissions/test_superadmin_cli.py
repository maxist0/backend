"""`python -m app.cli superadmin set|unset <email>` on the real database.

`set` is the way to the first platform role, before any admin interface
exists, so it must refuse the accounts a grant through the API refuses.
`unset` must work for any account: it is the emergency exit.
"""

import pytest
from fastapi.testclient import TestClient

from app import cli
from tests.helpers import (
    PERMISSIONS_ADMIN,
    CapturedEmails,
    Db,
    audit_events,
    bearer,
    forge_mfa_access_token,
    insert_platform_role,
    register_verified,
    user_id_of,
)
from tests.integration.modules.permissions.conftest import EligibleFactory

EMAIL = "alice@example.com"


def _output(text: str) -> list[str]:
    """The command's own lines: the app's JSON log lines on the stream are dropped."""
    return [line for line in text.splitlines() if not line.startswith("{")]


def _assignments(db: Db, user_id: str) -> list[dict[str, object]]:
    return [
        dict(row)
        for row in db.rows(
            "SELECT role, lower(valid) AS starts, upper(valid) AS ends, "
            "granted_by, grant_reason, revoked_at, revoked_by, revoke_reason "
            "FROM platform_role_assignments WHERE user_id = CAST(:u AS uuid) "
            "ORDER BY id",
            u=user_id,
        )
    ]


class TestSet:
    def test_it_makes_an_eligible_account_a_superadmin_from_now_on(
        self, db: Db, capsys: pytest.CaptureFixture[str], eligible: EligibleFactory
    ) -> None:
        alice = eligible("alice")

        code = cli.main(["superadmin", "set", EMAIL, "--reason", "first operator"])

        assert code == 0
        [row] = _assignments(db, alice)
        assert row["role"] == "superadmin"
        assert row["ends"] is None
        assert row["granted_by"] is None
        assert row["grant_reason"] == "first operator"
        assert row["revoked_at"] is None
        assignment = db.scalar("SELECT id FROM platform_role_assignments")
        assert _output(capsys.readouterr().out) == [
            f"superadmin granted: user {alice}, assignment {assignment}"
        ]

    def test_the_grant_is_audited_as_the_system_without_the_reason(
        self, db: Db, eligible: EligibleFactory
    ) -> None:
        eligible("alice")

        cli.main(["superadmin", "set", EMAIL, "--reason", "Carla Nordmann asked"])

        [event] = audit_events(db, "core.platform_role_granted", "alice")
        assert event["actor_type"] == "system"
        assert event["actor_pseudonym"] is None
        assert event["details"]["role"] == "superadmin"
        assert "Nordmann" not in str(event["details"])

    @pytest.mark.parametrize("spelling", ["ALICE@Example.COM", "  alice@example.com "])
    def test_the_address_is_matched_in_any_case_and_trimmed(
        self, db: Db, eligible: EligibleFactory, spelling: str
    ) -> None:
        alice = eligible("alice")

        assert cli.main(["superadmin", "set", spelling]) == 0

        assert len(_assignments(db, alice)) == 1

    @pytest.mark.usefixtures("open_admin")
    def test_the_new_superadmin_can_use_the_admin_api_with_a_second_factor(
        self, client: TestClient, eligible: EligibleFactory
    ) -> None:
        alice = eligible("alice")
        cli.main(["superadmin", "set", EMAIL])

        r = client.get(
            f"{PERMISSIONS_ADMIN}/me", headers=bearer(forge_mfa_access_token(alice))
        )

        assert r.json()["roles"] == ["superadmin"]
        assert "permissions:platform_role.assign" in r.json()["permissions"]

    @pytest.mark.parametrize(
        ("setup", "code"),
        [
            ("unknown", "user_not_found"),
            ("inactive", "platform_role_not_eligible"),
            ("unverified", "platform_role_not_eligible"),
            ("no-second-factor", "platform_role_not_eligible"),
            ("already-superadmin", "platform_role_overlap"),
        ],
    )
    def test_a_refusal_exits_with_1_names_the_code_and_writes_nothing(
        self,
        db: Db,
        capsys: pytest.CaptureFixture[str],
        client: TestClient,
        captured_emails: CapturedEmails,
        eligible: EligibleFactory,
        setup: str,
        code: str,
    ) -> None:
        if setup == "no-second-factor":
            register_verified(client, captured_emails)
        elif setup != "unknown":
            alice = eligible("alice")
            if setup == "inactive":
                db.execute("UPDATE users SET is_active = false")
            elif setup == "unverified":
                db.execute("UPDATE users SET is_email_verified = false")
            else:
                insert_platform_role(db, alice, "superadmin")
        before = db.scalar("SELECT count(*) FROM platform_role_assignments")

        exit_code = cli.main(["superadmin", "set", EMAIL])

        captured = capsys.readouterr()
        assert exit_code == 1
        assert f"error: {code}: " in _output(captured.err)[-1]
        assert _output(captured.out) == []
        assert db.scalar("SELECT count(*) FROM platform_role_assignments") == before
        assert not audit_events(db, "core.platform_role_granted")

    def test_a_missing_address_is_a_usage_error(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with pytest.raises(SystemExit) as exit_:
            cli.main(["superadmin", "set"])

        assert exit_.value.code == 2
        assert "email" in capsys.readouterr().err


class TestUnset:
    def test_it_ends_the_active_and_the_scheduled_superadmin_roles(
        self, db: Db, capsys: pytest.CaptureFixture[str], eligible: EligibleFactory
    ) -> None:
        alice = eligible("alice")
        active = insert_platform_role(db, alice, "superadmin")
        scheduled = insert_platform_role(db, alice, "superadmin", starts="1 day")

        code = cli.main(["superadmin", "unset", EMAIL, "--reason", "left"])

        assert code == 0
        assert _output(capsys.readouterr().out) == ["superadmin assignments revoked: 2"]
        rows = _assignments(db, alice)
        assert len(rows) == 2
        for row in rows:
            assert row["revoked_at"] is not None
            assert row["revoked_by"] is None
            assert row["revoke_reason"] == "left"
        events = audit_events(db, "core.platform_role_revoked", "alice")
        assert {e["details"]["assignment_id"] for e in events} == {active, scheduled}
        assert {e["actor_type"] for e in events} == {"system"}

    def test_it_leaves_other_roles_and_other_accounts_alone(
        self, db: Db, eligible: EligibleFactory
    ) -> None:
        alice = eligible("alice")
        bob = eligible("bob")
        insert_platform_role(db, alice, "superadmin")
        admin = insert_platform_role(db, alice, "admin")
        bobs = insert_platform_role(db, bob, "superadmin")

        cli.main(["superadmin", "unset", EMAIL])

        remaining = db.rows(
            "SELECT id FROM platform_role_assignments WHERE revoked_at IS NULL"
        )
        assert {str(row["id"]) for row in remaining} == {admin, bobs}

    def test_it_leaves_ended_and_revoked_assignments_as_they_were(
        self, db: Db, eligible: EligibleFactory
    ) -> None:
        alice = eligible("alice")
        insert_platform_role(db, alice, "superadmin", starts="-2 days", ends="-1 day")
        insert_platform_role(db, alice, "superadmin", revoked=True)
        before = _assignments(db, alice)

        assert cli.main(["superadmin", "unset", EMAIL, "--reason", "x"]) == 0

        assert _assignments(db, alice) == before
        assert not audit_events(db, "core.platform_role_revoked")

    def test_an_account_without_the_role_reports_zero(
        self, capsys: pytest.CaptureFixture[str], eligible: EligibleFactory
    ) -> None:
        eligible("alice")

        assert cli.main(["superadmin", "unset", EMAIL]) == 0

        assert _output(capsys.readouterr().out) == ["superadmin assignments revoked: 0"]

    def test_it_works_for_an_account_that_could_no_longer_get_the_role(
        self, db: Db, eligible: EligibleFactory
    ) -> None:
        """The emergency exit has no eligibility rules."""
        alice = eligible("alice")
        insert_platform_role(db, alice, "superadmin")
        db.execute("UPDATE users SET is_active = false, is_email_verified = false")
        db.execute("DELETE FROM mfa_recovery_codes")
        db.execute("DELETE FROM mfa_methods")

        assert cli.main(["superadmin", "unset", EMAIL]) == 0

        assert _assignments(db, alice)[0]["revoked_at"] is not None

    def test_an_unknown_address_exits_with_1(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert cli.main(["superadmin", "unset", "nobody@example.com"]) == 1

        assert "error: user_not_found: " in capsys.readouterr().err

    def test_the_roundtrip_leaves_the_history_of_both_changes(
        self, db: Db, eligible: EligibleFactory
    ) -> None:
        alice = eligible("alice")

        assert cli.main(["superadmin", "set", EMAIL]) == 0
        assert cli.main(["superadmin", "unset", EMAIL]) == 0
        assert cli.main(["superadmin", "set", EMAIL]) == 0

        rows = _assignments(db, user_id_of(db, "alice"))
        assert [row["revoked_at"] is not None for row in rows] == [True, False]
        assert len(audit_events(db, "core.platform_role_granted", "alice")) == 2
        assert len(audit_events(db, "core.platform_role_revoked", "alice")) == 1
        assert alice == user_id_of(db, "alice")
