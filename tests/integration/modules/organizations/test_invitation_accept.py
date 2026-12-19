"""`POST /invitations/accept`: join an organization with the token of the mailed link.

An invitation never creates an account or a session: the invited person signs
in or registers first (through `auth`, unchanged) and accepts afterwards. Only
the account whose address equals the invitation's may accept (case-insensitive,
addresses are stored in lower case). The link proves control of the mailbox,
so accepting verifies an unverified address with the same commit.
"""

import logging
import secrets
from collections.abc import Mapping

import pytest
from fastapi.testclient import TestClient
from httpx2 import Response

from tests.helpers import (
    INVITATIONS,
    CapturedEmails,
    Db,
    assert_problem,
    assert_rate_limited,
    assert_replayed,
    audit_events,
    audit_events_mentioning,
    backdate_starts,
    bearer,
    forge_expired_access_token,
    insert_invitation,
    keyed,
    log_events,
    log_text,
    new_idempotency_key,
    org_audit_events,
    pseudonym_of,
    run_parallel,
    verify_email,
)
from tests.integration.modules.organizations.conftest import (
    Account,
    AccountFactory,
    Duo,
    InviteFunction,
    JoinFunction,
    Org,
    OrgFactory,
    VerifyFunction,
)

ACCEPT = f"{INVITATIONS}/accept"
OTTO = "otto@example.com"
MEMBER_PERMISSIONS = [
    "organizations:group.read",
    "organizations:member.read",
    "organizations:role.read",
]


def _accept(
    client: TestClient,
    caller: Account,
    token: str,
    *,
    headers: dict[str, str] | None = None,
) -> Response:
    return client.post(ACCEPT, json={"token": token}, headers=headers or caller.headers)


def _invitation(db: Db, invitation_id: str) -> Mapping[str, object]:
    return db.one(
        "SELECT ended_at, ended_by, end_reason, accepted_user_id, email "
        "FROM invitations WHERE id = CAST(:i AS uuid)",
        i=invitation_id,
    )


def _memberships(db: Db, org: Org, user: Account) -> list[Mapping[str, object]]:
    return [
        dict(row)
        for row in db.rows(
            "SELECT ended_at, upper_inf(valid) AS open "
            "FROM memberships WHERE org_id = CAST(:o AS uuid) "
            "AND user_id = CAST(:u AS uuid)",
            o=org.id,
            u=user.id,
        )
    ]


def _assignments(db: Db, org: Org, user: Account) -> list[Mapping[str, object]]:
    return [
        dict(row)
        for row in db.rows(
            "SELECT role_id, principal_type, granted_by, grant_reason, revoked_at, "
            "upper_inf(valid) AS open FROM org_role_assignments "
            "WHERE org_id = CAST(:o AS uuid) AND principal_id = CAST(:u AS uuid)",
            o=org.id,
            u=user.id,
        )
    ]


def _verified(db: Db, user: Account) -> bool:
    return bool(
        db.scalar(
            "SELECT is_email_verified FROM users WHERE id = CAST(:u AS uuid)",
            u=user.id,
        )
    )


class TestAccept:
    def test_an_unverified_account_with_the_invited_address_joins_and_is_verified(
        self,
        client: TestClient,
        db: Db,
        duo: Duo,
        invite: InviteFunction,
    ) -> None:
        otto = duo.outsider
        invited = invite(duo.org, duo.owner, OTTO, "member")
        assert not _verified(db, otto)

        r = _accept(client, otto, invited.token)

        assert r.status_code == 200, r.text
        body = r.json()
        assert set(body) == {"id", "name", "joined_at", "member_until"}
        assert (body["id"], body["name"], body["member_until"]) == (
            duo.org.id,
            "Acme",
            None,
        )
        assert body["joined_at"] is not None
        assert _verified(db, otto)
        [membership] = _memberships(db, duo.org, otto)
        assert membership["ended_at"] is None
        assert membership["open"] is True
        [assignment] = _assignments(db, duo.org, otto)
        assert str(assignment["role_id"]) == duo.org.roles["member"]
        assert assignment["principal_type"] == "user"
        assert str(assignment["granted_by"]) == duo.owner.id
        assert assignment["grant_reason"] is None
        assert assignment["revoked_at"] is None
        assert assignment["open"] is True
        row = _invitation(db, invited.id)
        assert row["end_reason"] == "accepted"
        assert str(row["accepted_user_id"]) == otto.id
        assert str(row["ended_by"]) == otto.id
        assert row["ended_at"] is not None

    def test_the_new_member_holds_exactly_the_invited_role(
        self,
        client: TestClient,
        db: Db,
        duo: Duo,
        invite: InviteFunction,
    ) -> None:
        otto = duo.outsider
        invited = invite(duo.org, duo.owner, OTTO, "member")
        _accept(client, otto, invited.token)
        # The database clock steps in Docker Desktop: a range that starts "now"
        # would not have started yet for the next second.
        backdate_starts(db, duo.org.id)

        r = client.get(f"{duo.org.url}/members/me/permissions", headers=otto.headers)

        assert r.status_code == 200, r.text
        assert r.json() == {
            "roles": [duo.org.roles["member"]],
            "groups": [],
            "permissions": MEMBER_PERMISSIONS,
        }
        assert client.get(duo.org.url, headers=otto.headers).status_code == 200
        listing = client.get(f"{duo.org.url}/members", headers=otto.headers)
        assert "otto" in {i["username"] for i in listing.json()["items"]}

    @pytest.mark.parametrize(
        ("role", "status"), [("guest", 403), ("member", 403), ("admin", 200)]
    )
    def test_each_invitable_role_gives_its_own_rights(
        self,
        client: TestClient,
        db: Db,
        duo: Duo,
        invite: InviteFunction,
        role: str,
        status: int,
    ) -> None:
        """Whether the new member may list invitations tells the role they got."""
        otto = duo.outsider
        invited = invite(duo.org, duo.owner, OTTO, role)
        _accept(client, otto, invited.token)
        backdate_starts(db, duo.org.id)

        r = client.get(f"{duo.org.url}/invitations", headers=otto.headers)

        assert r.status_code == status, r.text

    def test_an_existing_verified_account_joins_without_a_new_verification(
        self,
        client: TestClient,
        db: Db,
        duo: Duo,
        invite: InviteFunction,
        verify: VerifyFunction,
    ) -> None:
        otto = duo.outsider
        verify(otto)
        invited = invite(duo.org, duo.owner, OTTO)

        r = _accept(client, otto, invited.token)

        assert r.status_code == 200, r.text
        assert len(_memberships(db, duo.org, otto)) == 1
        assert audit_events(db, "users.email_verified", "otto") == []

    def test_the_address_is_matched_in_lower_case(
        self, client: TestClient, duo: Duo, invite: InviteFunction
    ) -> None:
        invited = invite(duo.org, duo.owner, "OTTO@Example.COM")

        r = _accept(client, duo.outsider, invited.token)

        assert r.status_code == 200, r.text

    def test_it_is_audited_as_an_acceptance_and_a_verification(
        self, client: TestClient, db: Db, duo: Duo, invite: InviteFunction
    ) -> None:
        otto = duo.outsider
        invited = invite(duo.org, duo.owner, OTTO)

        r = _accept(client, otto, invited.token)

        [accepted] = org_audit_events(
            db, "organizations.invitation_accepted", duo.org.id
        )
        pseudonym = pseudonym_of(db, otto.id)
        assert str(accepted["actor_pseudonym"]) == pseudonym
        assert accepted["target_ref"] == pseudonym
        assert set(accepted["details"]) == {
            "invitation_id",
            "membership_id",
            "assignment_id",
            "role_id",
        }
        assert accepted["details"]["invitation_id"] == invited.id
        assert accepted["details"]["role_id"] == duo.org.roles["member"]
        assert accepted["ip_address"] is not None
        [verified] = audit_events(db, "users.email_verified", "otto")
        assert verified["details"] == {"reason": "invitation"}
        assert verified["ip_address"] is not None
        assert audit_events_mentioning(db, OTTO) == 0
        assert r.status_code == 200

    def test_the_verification_link_mailed_at_registration_stops_working(
        self,
        client: TestClient,
        captured_emails: CapturedEmails,
        duo: Duo,
        invite: InviteFunction,
    ) -> None:
        """Verifying by invitation closes the open verification tokens."""
        old_link = captured_emails.latest_token(OTTO, "verify")
        invited = invite(duo.org, duo.owner, OTTO)

        _accept(client, duo.outsider, invited.token)

        assert verify_email(client, old_link).status_code == 400

    def test_accepting_twice_is_invitation_used(
        self, client: TestClient, db: Db, duo: Duo, invite: InviteFunction
    ) -> None:
        otto = duo.outsider
        invited = invite(duo.org, duo.owner, OTTO)
        assert _accept(client, otto, invited.token).status_code == 200

        again = _accept(client, otto, invited.token)

        assert_problem(again, 400, "invitation_used")
        assert len(_memberships(db, duo.org, otto)) == 1
        assert len(_assignments(db, duo.org, otto)) == 1

    def test_the_new_member_can_still_see_the_invitation_as_used_in_the_lookup(
        self, client: TestClient, duo: Duo, invite: InviteFunction
    ) -> None:
        invited = invite(duo.org, duo.owner, OTTO)
        _accept(client, duo.outsider, invited.token)

        r = client.post(f"{INVITATIONS}/lookup", json={"token": invited.token})

        assert_problem(r, 400, "invitation_used")

    def test_a_retry_with_the_same_key_replays_the_answer_and_joins_once(
        self, client: TestClient, db: Db, duo: Duo, invite: InviteFunction
    ) -> None:
        otto = duo.outsider
        invited = invite(duo.org, duo.owner, OTTO)
        headers = keyed(new_idempotency_key(), bearer(otto.token))

        first = _accept(client, otto, invited.token, headers=headers)
        retry = _accept(client, otto, invited.token, headers=headers)

        assert first.status_code == 200, first.text
        assert_replayed(first, retry)
        assert len(_memberships(db, duo.org, otto)) == 1
        assert (
            len(org_audit_events(db, "organizations.invitation_accepted", duo.org.id))
            == 1
        )


class TestRefusals:
    def test_another_account_cannot_accept_and_the_invitation_stays_open(
        self,
        client: TestClient,
        db: Db,
        account: AccountFactory,
        duo: Duo,
        invite: InviteFunction,
    ) -> None:
        mallory = account("mallory")
        invited = invite(duo.org, duo.owner, OTTO)

        r = _accept(client, mallory, invited.token)

        assert_problem(r, 409, "invitation_email_mismatch")
        assert _invitation(db, invited.id)["end_reason"] is None
        assert _memberships(db, duo.org, mallory) == []
        assert _assignments(db, duo.org, mallory) == []
        assert not _verified(db, mallory)
        assert (
            org_audit_events(db, "organizations.invitation_accepted", duo.org.id) == []
        )

    def test_a_verified_account_with_another_address_is_refused_too(
        self,
        client: TestClient,
        account: AccountFactory,
        duo: Duo,
        invite: InviteFunction,
        verify: VerifyFunction,
    ) -> None:
        mallory = account("mallory")
        verify(mallory)
        invited = invite(duo.org, duo.owner, OTTO)

        assert_problem(
            _accept(client, mallory, invited.token), 409, "invitation_email_mismatch"
        )

    def test_the_rightful_account_can_still_accept_after_a_refusal(
        self,
        client: TestClient,
        account: AccountFactory,
        duo: Duo,
        invite: InviteFunction,
    ) -> None:
        mallory = account("mallory")
        invited = invite(duo.org, duo.owner, OTTO)
        _accept(client, mallory, invited.token)

        assert _accept(client, duo.outsider, invited.token).status_code == 200

    def test_a_member_cannot_join_twice_and_the_invitation_stays_open(
        self,
        client: TestClient,
        db: Db,
        duo: Duo,
        invite: InviteFunction,
        join: JoinFunction,
    ) -> None:
        otto = duo.outsider
        invited = invite(duo.org, duo.owner, OTTO, "admin")
        join(duo.org, otto, "guest")

        r = _accept(client, otto, invited.token)

        assert_problem(r, 409, "already_member")
        assert _invitation(db, invited.id)["end_reason"] is None
        assert len(_memberships(db, duo.org, otto)) == 1
        [assignment] = _assignments(db, duo.org, otto)
        assert str(assignment["role_id"]) == duo.org.roles["guest"]
        assert not _verified(db, otto)

    def test_a_member_of_another_organization_joins_this_one(
        self,
        client: TestClient,
        duo: Duo,
        found_org: OrgFactory,
        invite: InviteFunction,
    ) -> None:
        otto = duo.outsider
        elsewhere = found_org(otto, "Ottos")
        invited = invite(duo.org, duo.owner, OTTO)

        r = _accept(client, otto, invited.token)

        assert r.status_code == 200, r.text
        assert client.get(elsewhere.url, headers=otto.headers).status_code == 200

    def test_a_former_member_can_join_again(
        self,
        client: TestClient,
        db: Db,
        duo: Duo,
        invite: InviteFunction,
    ) -> None:
        otto = duo.outsider
        first = invite(duo.org, duo.owner, OTTO)
        assert _accept(client, otto, first.token).status_code == 200
        db.execute(
            "UPDATE memberships SET ended_at = now() WHERE user_id = CAST(:u AS uuid)",
            u=otto.id,
        )
        second = invite(duo.org, duo.owner, OTTO)

        r = _accept(client, otto, second.token)

        assert r.status_code == 200, r.text
        assert len(_memberships(db, duo.org, otto)) == 2

    @pytest.mark.parametrize(
        ("kwargs", "code"),
        [
            ({"ended": "-1 hour", "reason": "revoked"}, "invitation_invalid"),
            ({"ended": "-1 hour", "reason": "superseded"}, "invitation_invalid"),
            ({"expires": "-1 hour"}, "invitation_expired"),
            ({"ended": "-1 hour", "reason": "accepted"}, "invitation_used"),
            ({"ended": "-1 hour", "reason": "declined"}, "invitation_used"),
        ],
        ids=["revoked", "superseded", "expired", "accepted", "declined"],
    )
    def test_a_link_that_cannot_be_used_is_refused_and_nothing_changes(
        self,
        client: TestClient,
        db: Db,
        duo: Duo,
        kwargs: dict[str, str],
        code: str,
    ) -> None:
        otto = duo.outsider
        token = secrets.token_urlsafe(32)
        insert_invitation(
            db,
            duo.org.id,
            OTTO,
            duo.org.roles["member"],
            duo.owner.id,
            token=token,
            accepted_user_id=otto.id if kwargs.get("reason") == "accepted" else None,
            **kwargs,
        )

        r = _accept(client, otto, token)

        assert_problem(r, 400, code)
        assert _memberships(db, duo.org, otto) == []
        assert not _verified(db, otto)

    def test_an_unknown_token_is_invitation_invalid(
        self, client: TestClient, duo: Duo
    ) -> None:
        r = _accept(client, duo.outsider, secrets.token_urlsafe(32))

        assert_problem(r, 400, "invitation_invalid")

    def test_a_token_of_a_resent_mail_replaces_the_first_one(
        self, client: TestClient, duo: Duo, invite: InviteFunction
    ) -> None:
        first = invite(duo.org, duo.owner, OTTO)
        second = invite(duo.org, duo.owner, OTTO, "guest")

        assert_problem(
            _accept(client, duo.outsider, first.token), 400, "invitation_invalid"
        )
        assert _accept(client, duo.outsider, second.token).status_code == 200

    def test_a_refusal_is_logged_with_the_reason_and_the_path_only(
        self,
        client: TestClient,
        duo: Duo,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        caplog.set_level(logging.INFO)
        token = secrets.token_urlsafe(32)

        _accept(client, duo.outsider, token)

        [event] = log_events(caplog, "organizations.invitation_refused")
        assert (event["reason"], event["path"]) == ("invalid", "accept")
        assert token not in log_text(caplog)
        assert OTTO not in log_text(caplog)

    @pytest.mark.parametrize(
        "body",
        [{}, {"token": ""}, {"token": "t" * 257}, {"token": 7}, {"token": None}],
        ids=["empty-body", "empty-token", "oversized", "number", "null"],
    )
    def test_a_missing_or_malformed_token_is_a_422(
        self, client: TestClient, duo: Duo, body: dict[str, object]
    ) -> None:
        r = client.post(ACCEPT, json=body, headers=duo.outsider.headers)

        assert_problem(r, 422, "validation_error")

    @pytest.mark.parametrize("field", ["email", "org_id", "role_id", "user_id"])
    def test_an_unknown_field_is_a_422(
        self, client: TestClient, duo: Duo, field: str
    ) -> None:
        r = client.post(
            ACCEPT, json={"token": "t", field: "x"}, headers=duo.outsider.headers
        )

        assert_problem(r, 422, "validation_error")


class TestAuthentication:
    def test_no_token_is_a_401_and_the_invitation_stays_open(
        self, client: TestClient, db: Db, duo: Duo, invite: InviteFunction
    ) -> None:
        invited = invite(duo.org, duo.owner, OTTO)

        r = client.post(ACCEPT, json={"token": invited.token})

        assert r.status_code == 401, r.text
        assert r.headers["www-authenticate"].startswith("Bearer")
        assert _invitation(db, invited.id)["end_reason"] is None

    @pytest.mark.parametrize("token", ["garbage", "a.b.c"])
    def test_an_invalid_access_token_is_a_401(
        self, client: TestClient, duo: Duo, invite: InviteFunction, token: str
    ) -> None:
        invited = invite(duo.org, duo.owner, OTTO)

        r = client.post(ACCEPT, json={"token": invited.token}, headers=bearer(token))

        assert r.status_code == 401, r.text

    def test_an_expired_access_token_is_a_401(
        self, client: TestClient, db: Db, duo: Duo, invite: InviteFunction
    ) -> None:
        invited = invite(duo.org, duo.owner, OTTO)

        r = client.post(
            ACCEPT,
            json={"token": invited.token},
            headers=bearer(forge_expired_access_token(duo.outsider.id)),
        )

        assert r.status_code == 401, r.text
        assert _invitation(db, invited.id)["end_reason"] is None

    def test_the_invitation_token_alone_is_no_credential(
        self, client: TestClient, db: Db, duo: Duo, invite: InviteFunction
    ) -> None:
        """Holding the link does not make anyone a member: an account must accept."""
        invited = invite(duo.org, duo.owner, OTTO)

        client.post(ACCEPT, json={"token": invited.token})

        assert db.scalar("SELECT count(*) FROM memberships") == 1

    def test_an_account_that_must_change_its_password_is_refused(
        self, client: TestClient, db: Db, duo: Duo, invite: InviteFunction
    ) -> None:
        invited = invite(duo.org, duo.owner, OTTO)
        db.execute("UPDATE users SET password_change_required = true")

        r = _accept(client, duo.outsider, invited.token)

        assert_problem(r, 403, "password_change_required")
        assert _invitation(db, invited.id)["end_reason"] is None


class TestRateLimits:
    def test_a_user_may_try_10_tokens_a_minute(
        self, client: TestClient, duo: Duo
    ) -> None:
        statuses = {
            _accept(client, duo.outsider, secrets.token_urlsafe(32)).status_code
            for _ in range(10)
        }

        r = _accept(client, duo.outsider, secrets.token_urlsafe(32))

        assert statuses == {400}
        assert_rate_limited(r, window=60)

    def test_another_user_is_not_limited_by_the_first(
        self, client: TestClient, duo: Duo
    ) -> None:
        for _ in range(11):
            _accept(client, duo.outsider, secrets.token_urlsafe(32))

        r = _accept(client, duo.owner, secrets.token_urlsafe(32))

        assert_problem(r, 400, "invitation_invalid")


class TestConcurrency:
    @pytest.mark.parametrize("attempt", range(3))
    def test_parallel_accepts_leave_exactly_one_membership_and_one_role(
        self,
        client: TestClient,
        db: Db,
        duo: Duo,
        invite: InviteFunction,
        attempt: int,
    ) -> None:
        """The invitation row lock lets one request win; the others see it used."""
        otto = duo.outsider
        invited = invite(duo.org, duo.owner, OTTO)

        results = run_parallel(4, lambda _: _accept(client, otto, invited.token))

        statuses = sorted(r.status_code for r in results)
        assert statuses == [200, 400, 400, 400], (attempt, [r.text for r in results])
        assert {r.json()["code"] for r in results if r.status_code == 400} == {
            "invitation_used"
        }
        assert len(_memberships(db, duo.org, otto)) == 1
        assert len(_assignments(db, duo.org, otto)) == 1
        assert _invitation(db, invited.id)["end_reason"] == "accepted"
        assert (
            len(org_audit_events(db, "organizations.invitation_accepted", duo.org.id))
            == 1
        )
        assert len(audit_events(db, "users.email_verified", "otto")) == 1

    @pytest.mark.parametrize("attempt", range(3))
    def test_an_accept_racing_a_revoke_ends_one_way_only(
        self,
        client: TestClient,
        db: Db,
        duo: Duo,
        invite: InviteFunction,
        attempt: int,
    ) -> None:
        """Either the member joined and the revoke found nothing, or the reverse."""
        otto = duo.outsider
        invited = invite(duo.org, duo.owner, OTTO)

        def act(i: int) -> Response:
            if i == 0:
                return _accept(client, otto, invited.token)
            return client.post(
                f"{duo.org.url}/invitations/{invited.id}/revoke",
                headers=duo.owner.headers,
            )

        accept, revoke = run_parallel(2, act)

        row = _invitation(db, invited.id)
        if accept.status_code == 200:
            assert (revoke.status_code, revoke.json()["code"]) == (
                404,
                "invitation_not_found",
            ), attempt
            assert row["end_reason"] == "accepted"
            assert len(_memberships(db, duo.org, otto)) == 1
        else:
            assert (accept.status_code, accept.json()["code"]) == (
                400,
                "invitation_invalid",
            ), attempt
            assert revoke.status_code == 200
            assert row["end_reason"] == "revoked"
            assert _memberships(db, duo.org, otto) == []
