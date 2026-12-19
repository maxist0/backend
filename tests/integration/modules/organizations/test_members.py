"""Listing members, removing a member, leaving.

A membership is never deleted: ending it fills `ended_at`, `ended_by` and
closes the range, and the member's open assignments are revoked with the
reason `membership_ended` in the same transaction.
"""

import uuid
from collections.abc import Mapping

import pytest
from fastapi.testclient import TestClient
from httpx2 import Response

from tests.helpers import (
    Db,
    assert_problem,
    assert_rate_limited,
    assert_replayed,
    audit_events_mentioning,
    bearer,
    insert_membership,
    insert_org_role_assignment,
    keyed,
    new_idempotency_key,
    org_audit_events,
    pseudonym_of,
)
from tests.integration.modules.organizations.conftest import (
    Account,
    AccountFactory,
    JoinFunction,
    Org,
    OrgFactory,
    Team,
)

MEMBER_KEYS = {
    "user_id",
    "username",
    "display_name",
    "joined_at",
    "member_until",
    "roles",
    "groups",
}


def _membership(db: Db, org: Org, user: Account) -> Mapping[str, object]:
    return db.one(
        "SELECT ended_at, ended_by, upper(valid) AS until, upper_inf(valid) AS open "
        "FROM memberships WHERE org_id = CAST(:o AS uuid) "
        "AND user_id = CAST(:u AS uuid)",
        o=org.id,
        u=user.id,
    )


def _assignments(db: Db, org: Org, user: Account) -> list[Mapping[str, object]]:
    return [
        dict(row)
        for row in db.rows(
            "SELECT revoked_at, revoked_by, revoke_reason, upper(valid) AS until "
            "FROM org_role_assignments WHERE org_id = CAST(:o AS uuid) "
            "AND principal_id = CAST(:u AS uuid) ORDER BY id",
            o=org.id,
            u=user.id,
        )
    ]


def _remove(client: TestClient, org: Org, caller: Account, target: str) -> Response:
    return client.delete(f"{org.url}/members/{target}", headers=caller.headers)


def _leave(client: TestClient, org: Org, caller: Account) -> Response:
    return client.post(f"{org.url}/members/me/leave", headers=caller.headers)


@pytest.fixture
def second_owner(account: AccountFactory, join: JoinFunction, team: Team) -> Account:
    """Pia owns Acme too, open-ended: there are two permanent owners."""
    pia = account("pia")
    join(team.org, pia, "owner")
    return pia


@pytest.fixture
def limited_owner(db: Db, account: AccountFactory, team: Team) -> Account:
    """Pia owns Acme until tomorrow: she does not count as a permanent owner."""
    pia = account("pia")
    insert_membership(db, team.org.id, pia.id)
    insert_org_role_assignment(
        db, team.org.id, team.org.roles["owner"], pia.id, ends="1 day"
    )
    return pia


class TestList:
    def test_a_member_lists_the_active_members_newest_first_with_their_roles(
        self, client: TestClient, team: Team
    ) -> None:
        r = client.get(f"{team.org.url}/members", headers=team.member.headers)

        assert r.status_code == 200, r.text
        body = r.json()
        assert body["next_cursor"] is None
        assert [item["username"] for item in body["items"]] == [
            "gus",
            "mia",
            "adam",
            "olga",
        ]
        assert all(set(item) == MEMBER_KEYS for item in body["items"])
        roles = {item["username"]: item["roles"] for item in body["items"]}
        assert roles == {
            "olga": [team.org.roles["owner"]],
            "adam": [team.org.roles["admin"]],
            "mia": [team.org.roles["member"]],
            "gus": [team.org.roles["guest"]],
        }
        assert {item["member_until"] for item in body["items"]} == {None}

    def test_the_list_shows_the_display_name_and_no_private_data(
        self, client: TestClient, db: Db, team: Team
    ) -> None:
        db.execute(
            "UPDATE users SET display_name = 'Mia Muster' WHERE username = 'mia'"
        )

        r = client.get(f"{team.org.url}/members", headers=team.admin.headers)

        mia = next(i for i in r.json()["items"] if i["username"] == "mia")
        assert mia["display_name"] == "Mia Muster"
        text = r.text
        for private in ("@example.com", "password", "hash", "token"):
            assert private not in text

    @pytest.mark.parametrize(
        "shape",
        [
            ("-2 hours", "-1 hour", False),
            ("-1 hour", None, True),
            ("1 hour", None, False),
        ],
        ids=["ended-by-range", "ended-by-removal", "not-started"],
    )
    def test_a_membership_that_does_not_count_now_is_not_listed(
        self,
        client: TestClient,
        db: Db,
        account: AccountFactory,
        team: Team,
        shape: tuple[str, str | None, bool],
    ) -> None:
        starts, ends, ended = shape
        former = account("former")
        insert_membership(
            db, team.org.id, former.id, starts=starts, ends=ends, ended=ended
        )

        r = client.get(f"{team.org.url}/members", headers=team.owner.headers)

        assert "former" not in {item["username"] for item in r.json()["items"]}

    def test_a_member_with_an_end_date_is_listed_with_it(
        self, client: TestClient, db: Db, account: AccountFactory, team: Team
    ) -> None:
        limited = account("limited")
        insert_membership(db, team.org.id, limited.id, ends="2 days")

        r = client.get(f"{team.org.url}/members", headers=team.owner.headers)

        item = next(i for i in r.json()["items"] if i["username"] == "limited")
        assert item["member_until"] is not None

    def test_only_roles_that_count_now_are_listed(
        self, client: TestClient, db: Db, team: Team
    ) -> None:
        mia = team.member
        org = team.org
        insert_org_role_assignment(db, org.id, org.roles["admin"], mia.id, revoked=True)
        insert_org_role_assignment(
            db, org.id, org.roles["owner"], mia.id, starts="-2 hours", ends="-1 hour"
        )
        insert_org_role_assignment(
            db, org.id, org.roles["owner"], mia.id, starts="1 hour"
        )
        insert_org_role_assignment(db, org.id, org.roles["guest"], mia.id)

        r = client.get(f"{org.url}/members", headers=team.owner.headers)

        item = next(i for i in r.json()["items"] if i["username"] == "mia")
        assert sorted(item["roles"]) == sorted(
            [org.roles["member"], org.roles["guest"]]
        )

    def test_a_member_without_a_role_is_listed_with_an_empty_role_list(
        self, client: TestClient, db: Db, account: AccountFactory, team: Team
    ) -> None:
        plain = account("plain")
        insert_membership(db, team.org.id, plain.id)

        r = client.get(f"{team.org.url}/members", headers=team.owner.headers)

        item = next(i for i in r.json()["items"] if i["username"] == "plain")
        assert item["roles"] == []

    def test_the_pages_follow_the_cursor(self, client: TestClient, team: Team) -> None:
        url = f"{team.org.url}/members"

        first = client.get(url, params={"limit": 3}, headers=team.owner.headers).json()
        second = client.get(
            url,
            params={"limit": 3, "cursor": first["next_cursor"]},
            headers=team.owner.headers,
        ).json()

        assert [i["username"] for i in first["items"]] == ["gus", "mia", "adam"]
        assert first["next_cursor"] is not None
        assert [i["username"] for i in second["items"]] == ["olga"]
        assert second["next_cursor"] is None

    @pytest.mark.parametrize(
        "params",
        [{"limit": 0}, {"limit": 101}, {"cursor": "junk"}],
        ids=["zero", "too-big", "bad-cursor"],
    )
    def test_invalid_paging_is_a_422(
        self, client: TestClient, team: Team, params: dict[str, str | int]
    ) -> None:
        r = client.get(
            f"{team.org.url}/members", params=params, headers=team.owner.headers
        )

        assert_problem(r, 422, "validation_error")


class TestRemove:
    def test_an_admin_ends_the_membership_and_revokes_every_role(
        self, client: TestClient, db: Db, team: Team
    ) -> None:
        insert_org_role_assignment(
            db, team.org.id, team.org.roles["guest"], team.member.id
        )
        insert_org_role_assignment(
            db, team.org.id, team.org.roles["admin"], team.member.id, starts="1 hour"
        )

        r = _remove(client, team.org, team.admin, team.member.id)

        assert r.status_code == 204, r.text
        assert r.content == b""
        membership = _membership(db, team.org, team.member)
        assert membership["ended_at"] is not None
        assert str(membership["ended_by"]) == team.admin.id
        assert membership["until"] is not None
        assignments = _assignments(db, team.org, team.member)
        assert len(assignments) == 3
        for row in assignments:
            assert row["revoked_at"] is not None
            assert str(row["revoked_by"]) == team.admin.id
            assert row["revoke_reason"] == "membership_ended"

    def test_the_removed_member_loses_every_right_with_the_same_token(
        self, client: TestClient, team: Team
    ) -> None:
        assert client.get(team.org.url, headers=team.member.headers).status_code == 200

        _remove(client, team.org, team.admin, team.member.id)

        assert_problem(
            client.get(team.org.url, headers=team.member.headers),
            404,
            "organization_not_found",
        )
        assert_problem(
            client.get(f"{team.org.url}/members", headers=team.member.headers),
            404,
            "organization_not_found",
        )
        listing = client.get("/api/v1/orgs", headers=team.member.headers).json()
        assert listing["items"] == []
        usernames = {
            i["username"]
            for i in client.get(
                f"{team.org.url}/members", headers=team.owner.headers
            ).json()["items"]
        }
        assert "mia" not in usernames

    def test_the_history_stays_nothing_is_deleted(
        self, client: TestClient, db: Db, team: Team
    ) -> None:
        memberships = db.scalar("SELECT count(*) FROM memberships")
        assignments = db.scalar("SELECT count(*) FROM org_role_assignments")

        _remove(client, team.org, team.admin, team.member.id)

        assert db.scalar("SELECT count(*) FROM memberships") == memberships
        assert db.scalar("SELECT count(*) FROM org_role_assignments") == assignments

    def test_assignments_that_were_closed_before_stay_as_they_were(
        self, client: TestClient, db: Db, team: Team
    ) -> None:
        insert_org_role_assignment(
            db, team.org.id, team.org.roles["owner"], team.member.id, revoked=True
        )
        insert_org_role_assignment(
            db,
            team.org.id,
            team.org.roles["owner"],
            team.member.id,
            starts="-2 hours",
            ends="-1 hour",
        )

        _remove(client, team.org, team.admin, team.member.id)

        rows = _assignments(db, team.org, team.member)
        reasons = sorted(str(row["revoke_reason"]) for row in rows)
        # The revoked one has no reason, the ended one is not revoked, the
        # member role is revoked by the removal.
        assert reasons == ["None", "None", "membership_ended"]
        assert sum(row["revoked_at"] is not None for row in rows) == 2

    def test_other_members_and_other_organizations_are_not_touched(
        self,
        client: TestClient,
        db: Db,
        account: AccountFactory,
        found_org: OrgFactory,
        join: JoinFunction,
        team: Team,
    ) -> None:
        elsewhere = found_org(account("zed"), "Zeds")
        join(elsewhere, team.member, "member")

        _remove(client, team.org, team.admin, team.member.id)

        assert _membership(db, elsewhere, team.member)["ended_at"] is None
        assert _assignments(db, elsewhere, team.member)[0]["revoked_at"] is None
        assert _membership(db, team.org, team.guest)["ended_at"] is None
        assert client.get(elsewhere.url, headers=team.member.headers).status_code == 200

    def test_it_is_audited_as_a_removal_and_a_revocation_per_role(
        self, client: TestClient, db: Db, team: Team
    ) -> None:
        _remove(client, team.org, team.admin, team.member.id)

        [removed] = org_audit_events(db, "organizations.member_removed", team.org.id)
        assert str(removed["actor_pseudonym"]) == pseudonym_of(db, team.admin.id)
        assert removed["target_ref"] == pseudonym_of(db, team.member.id)
        assert removed["details"]["membership_id"]
        assert removed["ip_address"] is not None
        [revoked] = org_audit_events(db, "organizations.role_revoked", team.org.id)
        assert revoked["target_ref"] == pseudonym_of(db, team.member.id)
        assert "membership_ended" not in str(revoked["details"])
        assert audit_events_mentioning(db, "membership_ended") == 0

    def test_an_owner_removes_an_admin(self, client: TestClient, team: Team) -> None:
        r = _remove(client, team.org, team.owner, team.admin.id)

        assert r.status_code == 204, r.text

    def test_an_admin_cannot_remove_an_owner(
        self, client: TestClient, db: Db, team: Team
    ) -> None:
        r = _remove(client, team.org, team.admin, team.owner.id)

        assert_problem(r, 403, "owner_only")
        assert _membership(db, team.org, team.owner)["ended_at"] is None
        assert all(
            row["revoked_at"] is None for row in _assignments(db, team.org, team.owner)
        )

    def test_an_owner_removes_another_permanent_owner(
        self, client: TestClient, db: Db, team: Team, second_owner: Account
    ) -> None:
        r = _remove(client, team.org, team.owner, second_owner.id)

        assert r.status_code == 204, r.text
        assert _membership(db, team.org, second_owner)["ended_at"] is not None

    def test_an_admin_removes_a_guest(
        self, client: TestClient, db: Db, team: Team
    ) -> None:
        r = _remove(client, team.org, team.admin, team.guest.id)

        assert r.status_code == 204, r.text
        assert _membership(db, team.org, team.guest)["ended_at"] is not None

    def test_an_admin_removes_another_admin(
        self,
        client: TestClient,
        db: Db,
        account: AccountFactory,
        join: JoinFunction,
        team: Team,
    ) -> None:
        second = account("ada")
        join(team.org, second, "admin")

        r = _remove(client, team.org, team.admin, second.id)

        assert r.status_code == 204, r.text
        assert _membership(db, team.org, second)["ended_at"] is not None

    def test_an_admin_removes_a_member_who_holds_no_role(
        self, client: TestClient, db: Db, account: AccountFactory, team: Team
    ) -> None:
        plain = account("plain")
        insert_membership(db, team.org.id, plain.id)

        r = _remove(client, team.org, team.admin, plain.id)

        assert r.status_code == 204, r.text

    @pytest.mark.usefixtures("member_holds_more")
    def test_an_admin_cannot_remove_a_member_who_holds_a_permission_they_lack(
        self, client: TestClient, db: Db, team: Team
    ) -> None:
        """The probe permission belongs to the member role only, not to admins."""
        r = _remove(client, team.org, team.admin, team.member.id)

        assert_problem(r, 403, "member_exceeds_own_permissions")
        assert _membership(db, team.org, team.member)["ended_at"] is None
        assert all(
            row["revoked_at"] is None for row in _assignments(db, team.org, team.member)
        )
        assert org_audit_events(db, "organizations.member_removed", team.org.id) == []

    @pytest.mark.usefixtures("member_holds_more")
    def test_an_owner_removes_a_member_whatever_they_hold(
        self, client: TestClient, db: Db, team: Team
    ) -> None:
        r = _remove(client, team.org, team.owner, team.member.id)

        assert r.status_code == 204, r.text
        assert _membership(db, team.org, team.member)["ended_at"] is not None

    @pytest.mark.usefixtures("member_holds_more")
    def test_the_check_compares_permissions_not_role_names(
        self, client: TestClient, db: Db, team: Team
    ) -> None:
        """Gus is a guest without permissions: an admin removes him as before."""
        r = _remove(client, team.org, team.admin, team.guest.id)

        assert r.status_code == 204, r.text
        assert _membership(db, team.org, team.guest)["ended_at"] is not None

    @pytest.mark.usefixtures("member_holds_more")
    def test_a_member_who_holds_more_than_an_admin_may_still_leave(
        self, client: TestClient, team: Team
    ) -> None:
        r = _leave(client, team.org, team.member)

        assert r.status_code == 204, r.text

    @pytest.mark.parametrize("role", ["owner", "admin"])
    def test_nobody_removes_themselves_they_leave(
        self, client: TestClient, db: Db, team: Team, role: str
    ) -> None:
        caller: Account = getattr(team, role)

        r = _remove(client, team.org, caller, caller.id)

        assert_problem(r, 403, "own_role_assignment")
        assert _membership(db, team.org, caller)["ended_at"] is None

    def test_an_unknown_user_is_a_404_member_not_found(
        self, client: TestClient, team: Team
    ) -> None:
        r = _remove(client, team.org, team.owner, str(uuid.uuid4()))

        assert_problem(r, 404, "member_not_found")

    def test_a_user_who_is_not_a_member_is_a_404_member_not_found(
        self, client: TestClient, team: Team
    ) -> None:
        r = _remove(client, team.org, team.owner, team.outsider.id)

        assert_problem(r, 404, "member_not_found")

    def test_a_former_member_is_a_404_member_not_found(
        self, client: TestClient, team: Team
    ) -> None:
        assert _remove(client, team.org, team.admin, team.member.id).status_code == 204

        r = _remove(client, team.org, team.admin, team.member.id)

        assert_problem(r, 404, "member_not_found")

    def test_the_last_permanent_owner_cannot_be_removed(
        self, client: TestClient, db: Db, team: Team, limited_owner: Account
    ) -> None:
        """Pia owns until tomorrow only, so Olga is the only permanent owner."""
        r = _remove(client, team.org, limited_owner, team.owner.id)

        assert_problem(r, 409, "last_owner")
        assert _membership(db, team.org, team.owner)["ended_at"] is None
        assert all(
            row["revoked_at"] is None for row in _assignments(db, team.org, team.owner)
        )
        assert org_audit_events(db, "organizations.member_removed", team.org.id) == []

    def test_an_owner_whose_membership_has_an_end_date_is_no_permanent_owner(
        self, client: TestClient, db: Db, account: AccountFactory, team: Team
    ) -> None:
        pia = account("pia")
        insert_membership(db, team.org.id, pia.id, ends="1 day")
        insert_org_role_assignment(db, team.org.id, team.org.roles["owner"], pia.id)

        r = _remove(client, team.org, pia, team.owner.id)

        assert_problem(r, 409, "last_owner")

    def test_a_limited_owner_may_be_removed_while_a_permanent_one_remains(
        self, client: TestClient, team: Team, limited_owner: Account
    ) -> None:
        r = _remove(client, team.org, team.owner, limited_owner.id)

        assert r.status_code == 204, r.text

    def test_a_malformed_user_id_is_a_422(self, client: TestClient, team: Team) -> None:
        r = client.delete(
            f"{team.org.url}/members/not-a-uuid", headers=team.owner.headers
        )

        assert_problem(r, 422, "validation_error")

    def test_the_route_is_rate_limited_per_user(
        self, client: TestClient, team: Team
    ) -> None:
        """30 a minute; the 31st is a 429 with `Retry-After`."""
        statuses = {
            _remove(client, team.org, team.owner, str(uuid.uuid4())).status_code
            for _ in range(30)
        }

        r = _remove(client, team.org, team.owner, str(uuid.uuid4()))

        assert statuses == {404}
        assert_rate_limited(r, window=60)

    def test_a_retry_with_the_same_key_replays_the_204_and_removes_once(
        self, client: TestClient, db: Db, team: Team
    ) -> None:
        key = new_idempotency_key()
        url = f"{team.org.url}/members/{team.member.id}"
        headers = keyed(key, bearer(team.admin.token))

        first = client.delete(url, headers=headers)
        retry = client.delete(url, headers=headers)

        assert first.status_code == 204, first.text
        assert_replayed(first, retry)
        assert (
            len(org_audit_events(db, "organizations.member_removed", team.org.id)) == 1
        )

    def test_a_replay_is_checked_again_so_a_removed_admin_gets_404(
        self, client: TestClient, db: Db, team: Team
    ) -> None:
        key = new_idempotency_key()
        url = f"{team.org.url}/members/{team.member.id}"
        headers = keyed(key, bearer(team.admin.token))
        assert client.delete(url, headers=headers).status_code == 204
        db.execute(
            "UPDATE memberships SET ended_at = now() WHERE user_id = CAST(:u AS uuid)",
            u=team.admin.id,
        )

        retry = client.delete(url, headers=headers)

        assert_problem(retry, 404, "organization_not_found")
        assert "Idempotent-Replayed" not in retry.headers


class TestLeave:
    def test_a_member_leaves_and_every_role_is_revoked(
        self, client: TestClient, db: Db, team: Team
    ) -> None:
        r = _leave(client, team.org, team.member)

        assert r.status_code == 204, r.text
        assert r.content == b""
        membership = _membership(db, team.org, team.member)
        assert membership["ended_at"] is not None
        assert str(membership["ended_by"]) == team.member.id
        [assignment] = _assignments(db, team.org, team.member)
        assert assignment["revoked_at"] is not None
        assert str(assignment["revoked_by"]) == team.member.id
        assert assignment["revoke_reason"] == "membership_ended"

    def test_a_guest_who_holds_no_permission_may_leave(
        self, client: TestClient, team: Team
    ) -> None:
        assert _leave(client, team.org, team.guest).status_code == 204

    def test_the_former_member_has_no_access_with_the_same_token(
        self, client: TestClient, team: Team
    ) -> None:
        _leave(client, team.org, team.admin)

        for path in ("", "/members", "/roles", "/members/me/permissions"):
            r = client.get(f"{team.org.url}{path}", headers=team.admin.headers)
            assert_problem(r, 404, "organization_not_found")
        assert (
            client.get("/api/v1/orgs", headers=team.admin.headers).json()["items"] == []
        )

    def test_it_is_audited_with_the_member_as_actor_and_target(
        self, client: TestClient, db: Db, team: Team
    ) -> None:
        _leave(client, team.org, team.member)

        [event] = org_audit_events(db, "organizations.member_left", team.org.id)
        pseudonym = pseudonym_of(db, team.member.id)
        assert str(event["actor_pseudonym"]) == pseudonym
        assert event["target_ref"] == pseudonym
        assert len(org_audit_events(db, "organizations.role_revoked", team.org.id)) == 1
        assert org_audit_events(db, "organizations.member_removed", team.org.id) == []

    def test_the_sole_owner_cannot_leave(
        self, client: TestClient, db: Db, team: Team
    ) -> None:
        r = _leave(client, team.org, team.owner)

        assert_problem(r, 409, "last_owner")
        assert _membership(db, team.org, team.owner)["ended_at"] is None
        assert org_audit_events(db, "organizations.member_left", team.org.id) == []
        assert client.get(team.org.url, headers=team.owner.headers).status_code == 200

    def test_an_owner_leaves_when_another_permanent_owner_remains(
        self, client: TestClient, team: Team, second_owner: Account
    ) -> None:
        r = _leave(client, team.org, team.owner)

        assert r.status_code == 204, r.text
        assert client.get(team.org.url, headers=second_owner.headers).status_code == 200

    @pytest.mark.usefixtures("limited_owner")
    def test_a_limited_owner_does_not_make_the_sole_permanent_owner_free_to_leave(
        self, client: TestClient, team: Team
    ) -> None:
        r = _leave(client, team.org, team.owner)

        assert_problem(r, 409, "last_owner")

    def test_a_limited_owner_leaves_freely_while_a_permanent_one_remains(
        self, client: TestClient, team: Team, limited_owner: Account
    ) -> None:
        """A limited owner leaves freely: Olga stays permanent."""
        assert _leave(client, team.org, limited_owner).status_code == 204

    def test_leaving_twice_is_a_404(self, client: TestClient, team: Team) -> None:
        assert _leave(client, team.org, team.member).status_code == 204

        assert_problem(
            _leave(client, team.org, team.member), 404, "organization_not_found"
        )

    def test_leaving_one_organization_keeps_the_others(
        self,
        client: TestClient,
        account: AccountFactory,
        found_org: OrgFactory,
        join: JoinFunction,
        team: Team,
    ) -> None:
        elsewhere = found_org(account("zed"), "Zeds")
        join(elsewhere, team.member, "member")

        _leave(client, team.org, team.member)

        ids = [
            i["id"]
            for i in client.get("/api/v1/orgs", headers=team.member.headers).json()[
                "items"
            ]
        ]
        assert ids == [elsewhere.id]

    def test_a_retry_with_the_same_key_replays_the_204(
        self, client: TestClient, db: Db, team: Team
    ) -> None:
        """A retried leave is answered from the stored 204, not with a 404."""
        key = new_idempotency_key()
        url = f"{team.org.url}/members/me/leave"
        headers = keyed(key, bearer(team.member.token))

        first = client.post(url, headers=headers)
        retry = client.post(url, headers=headers)

        assert first.status_code == 204, first.text
        assert_replayed(first, retry)
        assert len(org_audit_events(db, "organizations.member_left", team.org.id)) == 1
