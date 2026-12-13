"""The in-app path: list my invitations, accept or decline one by its id.

No token is involved: the verified address binds an invitation to the account.
An unverified address gets 403 `email_not_verified` (the link path is the way
to verify it). An invitation that is not addressed to the caller, or that has
ended, is a 404 `invitation_not_found`, the same as an id that does not exist.
"""

import uuid
from collections.abc import Mapping

import pytest
from fastapi.testclient import TestClient
from httpx2 import Response

from tests.helpers import (
    INVITATIONS,
    Db,
    assert_problem,
    assert_rate_limited,
    assert_replayed,
    audit_events,
    backdate_starts,
    bearer,
    forge_expired_access_token,
    insert_invitation,
    keyed,
    new_idempotency_key,
    org_audit_events,
    pseudonym_of,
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

OTTO = "otto@example.com"
DETAILS_KEYS = {"id", "email", "organization", "role", "invited_by", "expires_at"}
# What a caller of each route sends: method, path below `/invitations`, body.
ROUTES = [
    ("GET", "", None),
    ("POST", "/{id}/accept", None),
    ("POST", "/{id}/decline", None),
]
ROUTE_IDS = ["list", "accept", "decline"]


def _call(
    client: TestClient,
    route: tuple[str, str, None],
    caller: Account | None,
    invitation_id: str | None = None,
    *,
    headers: dict[str, str] | None = None,
) -> Response:
    method, path, _ = route
    url = INVITATIONS + path.format(id=invitation_id or uuid.uuid4())
    auth = caller.headers if caller else {}
    return client.request(method, url, headers=headers or auth)


def _accept(client: TestClient, caller: Account, invitation_id: str) -> Response:
    return client.post(f"{INVITATIONS}/{invitation_id}/accept", headers=caller.headers)


def _decline(client: TestClient, caller: Account, invitation_id: str) -> Response:
    return client.post(f"{INVITATIONS}/{invitation_id}/decline", headers=caller.headers)


def _mine(client: TestClient, caller: Account, **params: str | int) -> Response:
    return client.get(INVITATIONS, params=params, headers=caller.headers)


def _row(db: Db, invitation_id: str) -> Mapping[str, object]:
    return db.one(
        "SELECT ended_at, ended_by, end_reason, accepted_user_id "
        "FROM invitations WHERE id = CAST(:i AS uuid)",
        i=invitation_id,
    )


def _membership_count(db: Db, org: Org, user: Account) -> int:
    return int(
        db.scalar(
            "SELECT count(*) FROM memberships WHERE org_id = CAST(:o AS uuid) "
            "AND user_id = CAST(:u AS uuid)",
            o=org.id,
            u=user.id,
        )
    )


@pytest.fixture
def otto(duo: Duo, verify: VerifyFunction) -> Account:
    """The outsider, with a verified address."""
    verify(duo.outsider)
    return duo.outsider


class TestListMine:
    def test_it_lists_the_open_invitations_to_my_address_across_organizations(
        self,
        client: TestClient,
        account: AccountFactory,
        duo: Duo,
        found_org: OrgFactory,
        invite: InviteFunction,
        otto: Account,
    ) -> None:
        zed = account("zed")
        zeds = found_org(zed, "Zeds")
        first = invite(duo.org, duo.owner, OTTO, "guest")
        second = invite(zeds, zed, OTTO, "member")

        r = _mine(client, otto)

        assert r.status_code == 200, r.text
        body = r.json()
        assert body["next_cursor"] is None
        assert [item["id"] for item in body["items"]] == [second.id, first.id]
        assert all(set(item) == DETAILS_KEYS for item in body["items"])
        by_org = {item["organization"]["name"]: item for item in body["items"]}
        assert by_org["Acme"]["role"]["key"] == "guest"
        assert by_org["Acme"]["invited_by"]["username"] == "olga"
        assert by_org["Zeds"]["role"]["key"] == "member"
        assert {item["email"] for item in body["items"]} == {OTTO}

    def test_only_open_invitations_to_my_address_are_listed(
        self,
        client: TestClient,
        db: Db,
        account: AccountFactory,
        duo: Duo,
        found_org: OrgFactory,
        invite: InviteFunction,
        otto: Account,
    ) -> None:
        elsewhere = found_org(account("zed"), "Zeds")
        role = duo.org.roles["member"]
        by = duo.owner.id
        mine = invite(duo.org, duo.owner, OTTO)
        for reason in ("revoked", "declined", "accepted", "superseded"):
            insert_invitation(
                db, duo.org.id, OTTO, role, by, ended="-1 hour", reason=reason
            )
        # An invitation that ran out still holds its address's open slot, so
        # it lives in the other organization.
        insert_invitation(
            db, elsewhere.id, OTTO, elsewhere.roles["member"], by, expires="-1 hour"
        )
        insert_invitation(db, duo.org.id, "someone.else@example.com", role, by)

        r = _mine(client, otto)

        assert [item["id"] for item in r.json()["items"]] == [mine.id]

    def test_it_is_empty_without_invitations(
        self, client: TestClient, otto: Account
    ) -> None:
        r = _mine(client, otto)

        assert r.status_code == 200, r.text
        assert r.json() == {"items": [], "next_cursor": None}

    def test_no_entry_carries_a_token(
        self, client: TestClient, duo: Duo, invite: InviteFunction, otto: Account
    ) -> None:
        invited = invite(duo.org, duo.owner, OTTO)

        text = _mine(client, otto).text

        assert invited.token not in text
        assert "token" not in text

    def test_the_pages_follow_the_cursor(
        self,
        client: TestClient,
        account: AccountFactory,
        duo: Duo,
        found_org: OrgFactory,
        invite: InviteFunction,
        otto: Account,
    ) -> None:
        zed = account("zed")
        ids = [
            invite(duo.org, duo.owner, OTTO).id,
            invite(found_org(zed, "Zeds"), zed, OTTO).id,
            invite(found_org(zed, "Zeds Two"), zed, OTTO).id,
        ]

        first = _mine(client, otto, limit=2).json()
        second = _mine(client, otto, limit=2, cursor=first["next_cursor"]).json()

        assert [i["id"] for i in first["items"]] == [ids[2], ids[1]]
        assert first["next_cursor"] is not None
        assert [i["id"] for i in second["items"]] == [ids[0]]
        assert second["next_cursor"] is None

    @pytest.mark.parametrize(
        "params", [{"limit": 0}, {"limit": 101}, {"cursor": "junk"}]
    )
    def test_invalid_paging_is_a_422(
        self, client: TestClient, otto: Account, params: dict[str, str | int]
    ) -> None:
        assert_problem(_mine(client, otto, **params), 422, "validation_error")

    def test_an_unverified_address_is_refused_even_with_an_invitation(
        self, client: TestClient, duo: Duo, invite: InviteFunction
    ) -> None:
        invite(duo.org, duo.owner, OTTO)

        r = _mine(client, duo.outsider)

        assert_problem(r, 403, "email_not_verified")
        assert "Acme" not in r.text

    def test_a_member_sees_an_invitation_to_an_organization_they_already_belong_to(
        self,
        client: TestClient,
        duo: Duo,
        invite: InviteFunction,
        join: JoinFunction,
        otto: Account,
    ) -> None:
        """Listing does not hide it; accepting then answers `already_member`."""
        invited = invite(duo.org, duo.owner, OTTO)
        join(duo.org, otto, "guest")

        assert [i["id"] for i in _mine(client, otto).json()["items"]] == [invited.id]


class TestAccept:
    def test_a_verified_account_joins_by_the_id(
        self,
        client: TestClient,
        db: Db,
        duo: Duo,
        invite: InviteFunction,
        otto: Account,
    ) -> None:
        invited = invite(duo.org, duo.owner, OTTO, "member")

        r = _accept(client, otto, invited.id)

        assert r.status_code == 200, r.text
        body = r.json()
        assert (body["id"], body["name"], body["member_until"]) == (
            duo.org.id,
            "Acme",
            None,
        )
        row = _row(db, invited.id)
        assert row["end_reason"] == "accepted"
        assert str(row["accepted_user_id"]) == otto.id
        assert str(row["ended_by"]) == otto.id
        assignment = db.one(
            "SELECT role_id, granted_by FROM org_role_assignments "
            "WHERE principal_id = CAST(:u AS uuid) AND org_id = CAST(:o AS uuid)",
            u=otto.id,
            o=duo.org.id,
        )
        assert str(assignment["role_id"]) == duo.org.roles["member"]
        assert str(assignment["granted_by"]) == duo.owner.id
        backdate_starts(db, duo.org.id)
        assert client.get(duo.org.url, headers=otto.headers).status_code == 200

    def test_it_is_audited_and_verifies_nothing(
        self,
        client: TestClient,
        db: Db,
        duo: Duo,
        invite: InviteFunction,
        otto: Account,
    ) -> None:
        invited = invite(duo.org, duo.owner, OTTO)

        _accept(client, otto, invited.id)

        [event] = org_audit_events(db, "organizations.invitation_accepted", duo.org.id)
        assert str(event["actor_pseudonym"]) == pseudonym_of(db, otto.id)
        assert event["details"]["invitation_id"] == invited.id
        assert audit_events(db, "users.email_verified", "otto") == []

    def test_an_invitation_to_another_address_is_a_404_like_an_unknown_id(
        self,
        client: TestClient,
        db: Db,
        duo: Duo,
        otto: Account,
    ) -> None:
        foreign = insert_invitation(
            db,
            duo.org.id,
            "someone.else@example.com",
            duo.org.roles["member"],
            duo.owner.id,
        )

        r = _accept(client, otto, foreign)
        unknown = _accept(client, otto, str(uuid.uuid4()))

        assert_problem(r, 404, "invitation_not_found")
        assert r.json()["detail"] == unknown.json()["detail"]
        assert _row(db, foreign)["end_reason"] is None
        assert _membership_count(db, duo.org, otto) == 0

    @pytest.mark.parametrize(
        "reason", ["revoked", "superseded", "accepted", "declined"]
    )
    def test_an_ended_invitation_is_a_404(
        self, client: TestClient, db: Db, duo: Duo, otto: Account, reason: str
    ) -> None:
        ended = insert_invitation(
            db,
            duo.org.id,
            OTTO,
            duo.org.roles["member"],
            duo.owner.id,
            ended="-1 hour",
            reason=reason,
            accepted_user_id=otto.id if reason == "accepted" else None,
        )

        r = _accept(client, otto, ended)

        assert_problem(r, 404, "invitation_not_found")
        assert _membership_count(db, duo.org, otto) == 0

    def test_an_expired_invitation_is_a_400_and_stays_as_it_was(
        self, client: TestClient, db: Db, duo: Duo, otto: Account
    ) -> None:
        late = insert_invitation(
            db,
            duo.org.id,
            OTTO,
            duo.org.roles["member"],
            duo.owner.id,
            expires="-1 hour",
        )

        r = _accept(client, otto, late)

        assert_problem(r, 400, "invitation_expired")
        assert _membership_count(db, duo.org, otto) == 0

    def test_an_invitation_to_an_organization_i_belong_to_is_a_409_and_stays_open(
        self,
        client: TestClient,
        db: Db,
        duo: Duo,
        invite: InviteFunction,
        join: JoinFunction,
        otto: Account,
    ) -> None:
        invited = invite(duo.org, duo.owner, OTTO)
        join(duo.org, otto, "guest")

        r = _accept(client, otto, invited.id)

        assert_problem(r, 409, "already_member")
        assert _row(db, invited.id)["end_reason"] is None

    def test_an_unverified_account_must_verify_first(
        self, client: TestClient, db: Db, duo: Duo, invite: InviteFunction
    ) -> None:
        invited = invite(duo.org, duo.owner, OTTO)

        r = _accept(client, duo.outsider, invited.id)

        assert_problem(r, 403, "email_not_verified")
        assert _row(db, invited.id)["end_reason"] is None
        assert _membership_count(db, duo.org, duo.outsider) == 0

    def test_the_link_token_still_works_afterwards_for_the_same_invitation_only(
        self, client: TestClient, duo: Duo, invite: InviteFunction, otto: Account
    ) -> None:
        invited = invite(duo.org, duo.owner, OTTO)
        assert _accept(client, otto, invited.id).status_code == 200

        r = client.post(
            f"{INVITATIONS}/accept",
            json={"token": invited.token},
            headers=otto.headers,
        )

        assert_problem(r, 400, "invitation_used")

    def test_a_retry_with_the_same_key_replays_the_answer(
        self,
        client: TestClient,
        db: Db,
        duo: Duo,
        invite: InviteFunction,
        otto: Account,
    ) -> None:
        invited = invite(duo.org, duo.owner, OTTO)
        headers = keyed(new_idempotency_key(), bearer(otto.token))
        url = f"{INVITATIONS}/{invited.id}/accept"

        first = client.post(url, headers=headers)
        retry = client.post(url, headers=headers)

        assert first.status_code == 200, first.text
        assert_replayed(first, retry)
        assert _membership_count(db, duo.org, otto) == 1


class TestDecline:
    def test_declining_ends_the_invitation_and_its_link(
        self,
        client: TestClient,
        db: Db,
        duo: Duo,
        invite: InviteFunction,
        otto: Account,
    ) -> None:
        invited = invite(duo.org, duo.owner, OTTO)

        r = _decline(client, otto, invited.id)

        assert r.status_code == 204, r.text
        assert r.content == b""
        row = _row(db, invited.id)
        assert row["end_reason"] == "declined"
        assert str(row["ended_by"]) == otto.id
        assert row["accepted_user_id"] is None
        assert _membership_count(db, duo.org, otto) == 0
        lookup = client.post(f"{INVITATIONS}/lookup", json={"token": invited.token})
        assert_problem(lookup, 400, "invitation_used")
        accept = client.post(
            f"{INVITATIONS}/accept", json={"token": invited.token}, headers=otto.headers
        )
        assert_problem(accept, 400, "invitation_used")
        assert _mine(client, otto).json()["items"] == []

    def test_it_is_audited(
        self,
        client: TestClient,
        db: Db,
        duo: Duo,
        invite: InviteFunction,
        otto: Account,
    ) -> None:
        invited = invite(duo.org, duo.owner, OTTO)

        _decline(client, otto, invited.id)

        [event] = org_audit_events(db, "organizations.invitation_declined", duo.org.id)
        pseudonym = pseudonym_of(db, otto.id)
        assert str(event["actor_pseudonym"]) == pseudonym
        assert event["target_ref"] == pseudonym
        assert event["details"] == {"invitation_id": invited.id}
        assert event["ip_address"] is not None

    def test_a_second_decline_is_a_404(
        self, client: TestClient, duo: Duo, invite: InviteFunction, otto: Account
    ) -> None:
        invited = invite(duo.org, duo.owner, OTTO)
        assert _decline(client, otto, invited.id).status_code == 204

        assert_problem(_decline(client, otto, invited.id), 404, "invitation_not_found")

    def test_an_invitation_to_another_address_is_a_404_and_stays_open(
        self, client: TestClient, db: Db, duo: Duo, otto: Account
    ) -> None:
        foreign = insert_invitation(
            db,
            duo.org.id,
            "someone.else@example.com",
            duo.org.roles["member"],
            duo.owner.id,
        )

        assert_problem(_decline(client, otto, foreign), 404, "invitation_not_found")
        assert _row(db, foreign)["end_reason"] is None

    def test_an_expired_invitation_is_a_400(
        self, client: TestClient, db: Db, duo: Duo, otto: Account
    ) -> None:
        late = insert_invitation(
            db,
            duo.org.id,
            OTTO,
            duo.org.roles["member"],
            duo.owner.id,
            expires="-1 hour",
        )

        assert_problem(_decline(client, otto, late), 400, "invitation_expired")

    def test_an_unverified_account_must_verify_first(
        self, client: TestClient, db: Db, duo: Duo, invite: InviteFunction
    ) -> None:
        invited = invite(duo.org, duo.owner, OTTO)

        r = _decline(client, duo.outsider, invited.id)

        assert_problem(r, 403, "email_not_verified")
        assert _row(db, invited.id)["end_reason"] is None

    def test_an_invited_address_can_be_invited_again_after_a_decline(
        self, client: TestClient, duo: Duo, invite: InviteFunction, otto: Account
    ) -> None:
        first = invite(duo.org, duo.owner, OTTO)
        _decline(client, otto, first.id)

        second = invite(duo.org, duo.owner, OTTO, "guest")

        assert [i["id"] for i in _mine(client, otto).json()["items"]] == [second.id]

    def test_a_retry_with_the_same_key_replays_the_204_and_declines_once(
        self,
        client: TestClient,
        db: Db,
        duo: Duo,
        invite: InviteFunction,
        otto: Account,
    ) -> None:
        invited = invite(duo.org, duo.owner, OTTO)
        headers = keyed(new_idempotency_key(), bearer(otto.token))
        url = f"{INVITATIONS}/{invited.id}/decline"

        first = client.post(url, headers=headers)
        retry = client.post(url, headers=headers)

        assert first.status_code == 204, first.text
        assert_replayed(first, retry)
        assert (
            len(org_audit_events(db, "organizations.invitation_declined", duo.org.id))
            == 1
        )


class TestAnyRoute:
    @pytest.mark.parametrize("route", ROUTES, ids=ROUTE_IDS)
    def test_no_token_is_a_401(
        self, client: TestClient, route: tuple[str, str, None]
    ) -> None:
        r = _call(client, route, None)

        assert r.status_code == 401, r.text
        assert r.headers["www-authenticate"].startswith("Bearer")

    @pytest.mark.parametrize("route", ROUTES, ids=ROUTE_IDS)
    @pytest.mark.parametrize("token", ["garbage", "a.b.c"])
    def test_an_invalid_token_is_a_401(
        self, client: TestClient, route: tuple[str, str, None], token: str
    ) -> None:
        r = _call(client, route, None, headers=bearer(token))

        assert r.status_code == 401, r.text

    @pytest.mark.parametrize("route", ROUTES, ids=ROUTE_IDS)
    def test_an_expired_token_is_a_401(
        self, client: TestClient, route: tuple[str, str, None], otto: Account
    ) -> None:
        token = forge_expired_access_token(otto.id)

        r = _call(client, route, None, headers=bearer(token))

        assert r.status_code == 401, r.text

    @pytest.mark.parametrize("route", ROUTES, ids=ROUTE_IDS)
    def test_an_account_that_must_change_its_password_is_refused(
        self,
        client: TestClient,
        db: Db,
        route: tuple[str, str, None],
        otto: Account,
    ) -> None:
        db.execute("UPDATE users SET password_change_required = true")

        r = _call(client, route, otto)

        assert_problem(r, 403, "password_change_required")

    @pytest.mark.parametrize("route", ROUTES[1:], ids=ROUTE_IDS[1:])
    def test_a_malformed_id_is_a_422(
        self, client: TestClient, route: tuple[str, str, None], otto: Account
    ) -> None:
        r = _call(client, route, otto, "not-a-uuid")

        assert_problem(r, 422, "validation_error")

    @pytest.mark.parametrize("route", ROUTES[1:], ids=ROUTE_IDS[1:])
    def test_an_unknown_id_is_a_404(
        self, client: TestClient, route: tuple[str, str, None], otto: Account
    ) -> None:
        assert_problem(_call(client, route, otto), 404, "invitation_not_found")

    def test_accept_and_decline_share_a_limit_of_30_a_minute(
        self, client: TestClient, otto: Account
    ) -> None:
        statuses = {
            (_accept if i % 2 else _decline)(
                client, otto, str(uuid.uuid4())
            ).status_code
            for i in range(30)
        }

        r = _accept(client, otto, str(uuid.uuid4()))

        assert statuses == {404}
        assert_rate_limited(r, window=60)
