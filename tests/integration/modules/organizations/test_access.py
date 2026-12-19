"""Who may call which organization route, and what a membership or a role changes.

Every route needs a valid access token. Every route under `/orgs/{org_id}`
needs an active membership; without one the answer is 404
`organization_not_found`, the same as for an organization that does not exist.
A member who lacks the permission of the route gets 403 `permission_denied`.
Rights are read from the database on every request, so they follow a change
under the same token.

The permissions of the default roles come from the module's declarations:
owner and admin hold all nine, member holds the three read permissions, guest
holds none. The transfer route is guarded by "the giver themselves, or
`role.assign`" instead of one named permission; with random ids nobody is the
giver, so only staff pass.
"""

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from httpx2 import Response

from tests.helpers import (
    ORGS,
    Db,
    assert_problem,
    bearer,
    forge_access_token,
    forge_mfa_access_token,
    insert_membership,
    insert_org_role_assignment,
    insert_platform_role,
    jwt_secret,
)
from tests.integration.modules.organizations.conftest import (
    Account,
    AccountFactory,
    Duo,
    JoinFunction,
    Org,
    OrgFactory,
    Team,
)

PROBLEM_KEYS = {"type", "title", "status", "detail", "code", "request_id"}
ROLES = ("owner", "admin", "member", "guest")


@dataclass(frozen=True)
class Route:
    """One route under an organization, with a body that is valid for it.

    Attributes:
        name: Test id.
        method: HTTP method.
        path: Path below the organization; `{user}`, `{assignment}`,
            `{invitation}`, `{role}` and `{group}` are random ids.
        body: A valid JSON body, if the route takes one.
        holders: The default roles that pass the guards; `None` for a route
            only a membership guards.
        reached: Status and code of a holder's call (the guards passed, the
            random ids unknown); `None` for a success.
        ok: The success status when `reached` is `None`.
    """

    name: str
    method: str
    path: str
    body: dict[str, object] | None
    holders: frozenset[str] | None
    reached: tuple[int, str] | None
    ok: int = 200


BODY_ASSIGN: dict[str, object] = {
    "user_id": str(uuid.uuid4()),
    "role_id": str(uuid.uuid4()),
}
BODY_INVITE: dict[str, object] = {
    "email": "newcomer@example.com",
    "role_id": str(uuid.uuid4()),
}
BODY_TRANSFER: dict[str, object] = {
    "from_user_id": str(uuid.uuid4()),
    "to_user_id": str(uuid.uuid4()),
}
EXPLAIN = "/members/{user}/permissions/explain?permission=organizations:role.read"
STAFF = frozenset({"owner", "admin"})
READERS = frozenset({"owner", "admin", "member"})

ORG_ROUTES = [
    Route("get-org", "GET", "", None, None, None),
    Route("rename", "PATCH", "", {"name": "Renamed"}, STAFF, None),
    Route("my-permissions", "GET", "/members/me/permissions", None, None, None),
    Route("leave", "POST", "/members/me/leave", None, None, None),
    Route("members", "GET", "/members", None, READERS, None),
    Route(
        "remove-member",
        "DELETE",
        "/members/{user}",
        None,
        STAFF,
        (404, "member_not_found"),
    ),
    Route("roles", "GET", "/roles", None, READERS, None),
    Route("catalogue", "GET", "/permissions/catalogue", None, READERS, None),
    Route("assignments", "GET", "/role-assignments", None, READERS, None),
    Route(
        "assign",
        "POST",
        "/role-assignments",
        BODY_ASSIGN,
        STAFF,
        (404, "role_not_found"),
    ),
    Route(
        "revoke",
        "POST",
        "/role-assignments/{assignment}/revoke",
        {},
        STAFF,
        (404, "role_assignment_not_found"),
    ),
    Route("invitations", "GET", "/invitations", None, STAFF, None),
    Route(
        "invite", "POST", "/invitations", BODY_INVITE, STAFF, (404, "role_not_found")
    ),
    Route(
        "revoke-invitation",
        "POST",
        "/invitations/{invitation}/revoke",
        None,
        STAFF,
        (404, "invitation_not_found"),
    ),
    Route("explain", "GET", EXPLAIN, None, READERS, (404, "member_not_found")),
    Route(
        "create-role",
        "POST",
        "/roles",
        {"name": "Auditor", "permissions": ["nobody:thing.use"]},
        STAFF,
        (400, "unknown_permission"),
    ),
    Route(
        "edit-role",
        "PATCH",
        "/roles/{role}",
        {"name": "Renamed"},
        STAFF,
        (404, "role_not_found"),
    ),
    Route(
        "delete-role", "DELETE", "/roles/{role}", None, STAFF, (404, "role_not_found")
    ),
    Route(
        "role-changes",
        "GET",
        "/roles/{role}/changes",
        None,
        READERS,
        (404, "role_not_found"),
    ),
    Route(
        "preview-role",
        "POST",
        "/roles/{role}/preview",
        {"permissions": []},
        STAFF,
        (404, "role_not_found"),
    ),
    Route(
        "transfer-role",
        "POST",
        "/roles/{role}/transfer",
        BODY_TRANSFER,
        STAFF,
        (404, "role_not_found"),
    ),
    Route("groups", "GET", "/groups", None, READERS, None),
    Route("create-group", "POST", "/groups", {"name": "Team"}, STAFF, None, 201),
    Route(
        "edit-group",
        "PATCH",
        "/groups/{group}",
        {"name": "Renamed"},
        STAFF,
        (404, "group_not_found"),
    ),
    Route(
        "delete-group",
        "DELETE",
        "/groups/{group}",
        None,
        STAFF,
        (404, "group_not_found"),
    ),
    Route(
        "group-members",
        "GET",
        "/groups/{group}/members",
        None,
        READERS,
        (404, "group_not_found"),
    ),
    Route(
        "add-group-member",
        "POST",
        "/groups/{group}/members",
        {"user_id": str(uuid.uuid4())},
        STAFF,
        (404, "group_not_found"),
    ),
    Route(
        "remove-group-member",
        "DELETE",
        "/groups/{group}/members/{user}",
        None,
        STAFF,
        (404, "group_not_found"),
    ),
]
GUARDED = [route for route in ORG_ROUTES if route.holders is not None]
IDS = [route.name for route in ORG_ROUTES]
GUARDED_IDS = [route.name for route in GUARDED]
LIST_AND_CREATE = [
    ("GET", ORGS, None),
    ("POST", ORGS, {"name": "Acme"}),
]


def _call(
    client: TestClient,
    route: Route,
    org_id: str,
    token: str | None,
    *,
    headers: dict[str, str] | None = None,
) -> Response:
    path = route.path.format(
        user=uuid.uuid4(),
        assignment=uuid.uuid4(),
        invitation=uuid.uuid4(),
        role=uuid.uuid4(),
        group=uuid.uuid4(),
    )
    return client.request(
        route.method,
        f"{ORGS}/{org_id}{path}",
        json=route.body,
        headers={**(bearer(token) if token else {}), **(headers or {})},
    )


def _without_request_id(r: Response) -> dict[str, object]:
    body: dict[str, object] = r.json()
    return {key: value for key, value in body.items() if key != "request_id"}


def _assert_problem_body(r: Response) -> None:
    assert r.headers["content-type"] == "application/problem+json"
    assert set(r.json()) >= PROBLEM_KEYS
    assert r.json()["request_id"] == r.headers["X-Request-ID"]


class TestAuthentication:
    @pytest.mark.parametrize("route", ORG_ROUTES, ids=IDS)
    def test_no_token_is_refused(
        self, client: TestClient, duo: Duo, route: Route
    ) -> None:
        r = _call(client, route, duo.org.id, None)

        assert r.status_code == 401, r.text
        assert r.headers["www-authenticate"].startswith("Bearer")
        _assert_problem_body(r)

    @pytest.mark.parametrize("route", ORG_ROUTES, ids=IDS)
    @pytest.mark.parametrize("token", ["garbage", "a.b.c", "Bearer"])
    def test_an_invalid_token_is_refused(
        self, client: TestClient, duo: Duo, route: Route, token: str
    ) -> None:
        assert _call(client, route, duo.org.id, token).status_code == 401

    @pytest.mark.parametrize("route", ORG_ROUTES, ids=IDS)
    def test_an_expired_token_is_refused_even_for_the_owner(
        self, client: TestClient, duo: Duo, route: Route
    ) -> None:
        past = datetime.now(UTC) - timedelta(hours=1)
        token = forge_access_token(
            duo.owner.id,
            secret=jwt_secret(),
            iat=past,
            nbf=past,
            exp=past + timedelta(minutes=5),
        )

        assert _call(client, route, duo.org.id, token).status_code == 401

    @pytest.mark.parametrize("route", ORG_ROUTES, ids=IDS)
    def test_a_token_signed_with_another_key_is_refused(
        self, client: TestClient, duo: Duo, route: Route
    ) -> None:
        token = forge_access_token(duo.owner.id, secret="another-key-" + "x" * 32)

        assert _call(client, route, duo.org.id, token).status_code == 401

    @pytest.mark.parametrize(("method", "path", "body"), LIST_AND_CREATE)
    def test_the_organization_list_and_creation_need_a_token(
        self, client: TestClient, method: str, path: str, body: dict[str, str] | None
    ) -> None:
        r = client.request(method, path, json=body)

        assert r.status_code == 401, r.text
        assert r.headers["www-authenticate"].startswith("Bearer")

    def test_a_token_of_an_unknown_user_is_refused(
        self, client: TestClient, duo: Duo
    ) -> None:
        token = forge_access_token(str(uuid.uuid4()), secret=jwt_secret())

        r = client.get(duo.org.url, headers=bearer(token))

        assert r.status_code == 401, r.text


class TestMembershipIsRequired:
    @pytest.mark.parametrize("route", ORG_ROUTES, ids=IDS)
    def test_a_non_member_gets_404_organization_not_found(
        self, client: TestClient, duo: Duo, route: Route
    ) -> None:
        r = _call(client, route, duo.org.id, duo.outsider.token)

        assert_problem(r, 404, "organization_not_found")
        _assert_problem_body(r)

    @pytest.mark.parametrize("route", ORG_ROUTES, ids=IDS)
    def test_an_unknown_organization_gets_the_same_answer_as_a_non_member(
        self, client: TestClient, duo: Duo, route: Route
    ) -> None:
        """The two answers must not tell an existing organization from a missing one."""
        stranger = _call(client, route, duo.org.id, duo.outsider.token)
        unknown = _call(client, route, str(uuid.uuid4()), duo.owner.token)

        assert unknown.status_code == stranger.status_code == 404
        assert _without_request_id(unknown) == _without_request_id(stranger)

    @pytest.mark.parametrize("route", ORG_ROUTES, ids=IDS)
    def test_a_malformed_organization_id_is_a_422(
        self, client: TestClient, duo: Duo, route: Route
    ) -> None:
        r = _call(client, route, "not-a-uuid", duo.owner.token)

        assert_problem(r, 422, "validation_error")

    @pytest.mark.parametrize("route", ORG_ROUTES, ids=IDS)
    @pytest.mark.parametrize(
        "shape",
        [
            ("-2 hours", "-1 hour", False),
            ("-1 hour", None, True),
            ("1 hour", None, False),
        ],
        ids=["ended-by-range", "ended-by-removal", "not-started"],
    )
    def test_a_membership_that_does_not_count_now_is_no_membership(
        self,
        client: TestClient,
        db: Db,
        account: AccountFactory,
        duo: Duo,
        route: Route,
        shape: tuple[str, str | None, bool],
    ) -> None:
        """`shape` is start, end (database intervals) and whether it was ended."""
        starts, ends, ended = shape
        former = account("former")
        insert_membership(
            db, duo.org.id, former.id, starts=starts, ends=ends, ended=ended
        )

        r = _call(client, route, duo.org.id, former.token)

        assert_problem(r, 404, "organization_not_found")

    @pytest.mark.parametrize("route", ORG_ROUTES, ids=IDS)
    def test_a_member_without_a_role_is_still_a_member(
        self,
        client: TestClient,
        db: Db,
        account: AccountFactory,
        duo: Duo,
        route: Route,
    ) -> None:
        """A member without any role passes the membership check (no 404)."""
        plain = account("plain")
        insert_membership(db, duo.org.id, plain.id)

        r = _call(client, route, duo.org.id, plain.token)

        assert not (
            r.status_code == 404 and r.json()["code"] == "organization_not_found"
        )


class TestPermissions:
    @pytest.mark.parametrize("route", GUARDED, ids=GUARDED_IDS)
    @pytest.mark.parametrize("role", ROLES)
    def test_a_role_passes_the_guard_exactly_when_it_holds_the_permission(
        self, client: TestClient, team: Team, route: Route, role: str
    ) -> None:
        caller: Account = getattr(team, role)
        assert route.holders is not None

        r = _call(client, route, team.org.id, caller.token)

        if role in route.holders:
            if route.reached is None:
                assert r.status_code == route.ok, r.text
            else:
                assert_problem(r, *route.reached)
        else:
            assert_problem(r, 403, "permission_denied")
            _assert_problem_body(r)

    @pytest.mark.parametrize("route", GUARDED, ids=GUARDED_IDS)
    def test_a_member_without_any_role_holds_nothing(
        self,
        client: TestClient,
        db: Db,
        account: AccountFactory,
        team: Team,
        route: Route,
    ) -> None:
        plain = account("plain")
        insert_membership(db, team.org.id, plain.id)

        assert_problem(
            _call(client, route, team.org.id, plain.token), 403, "permission_denied"
        )

    @pytest.mark.parametrize("route", ORG_ROUTES, ids=IDS)
    def test_the_platform_superadmin_has_no_organization_rights(
        self,
        client: TestClient,
        db: Db,
        account: AccountFactory,
        team: Team,
        route: Route,
    ) -> None:
        """Platform roles and organization roles are separate scopes."""
        root = account("root")
        insert_platform_role(db, root.id, "superadmin")

        r = _call(client, route, team.org.id, forge_mfa_access_token(root.id))

        assert_problem(r, 404, "organization_not_found")


class TestAnotherOrganization:
    """BOLA: rights in one organization give nothing in another."""

    @pytest.fixture
    def zed(self, account: AccountFactory) -> Account:
        return account("zed")

    @pytest.fixture
    def second(
        self, zed: Account, found_org: OrgFactory, join: JoinFunction, team: Team
    ) -> Org:
        """Zed's organization; Adam (admin of Acme) is only a guest there."""
        org = found_org(zed, "Zeds")
        join(org, team.admin, "guest")
        join(org, team.member)
        return org

    @pytest.mark.parametrize("route", GUARDED, ids=GUARDED_IDS)
    def test_an_admin_of_one_organization_is_only_a_guest_in_another(
        self, client: TestClient, team: Team, second: Org, route: Route
    ) -> None:
        r = _call(client, route, second.id, team.admin.token)

        assert_problem(r, 403, "permission_denied")

    @pytest.mark.parametrize("route", ORG_ROUTES, ids=IDS)
    def test_an_admin_of_one_organization_is_a_stranger_to_a_third(
        self,
        client: TestClient,
        team: Team,
        found_org: OrgFactory,
        account: AccountFactory,
        route: Route,
    ) -> None:
        third = found_org(account("third-owner"), "Third")

        r = _call(client, route, third.id, team.admin.token)

        assert_problem(r, 404, "organization_not_found")

    @pytest.mark.usefixtures("second")
    def test_the_organizations_of_a_user_list_only_their_own(
        self, client: TestClient, team: Team
    ) -> None:
        r = client.get(ORGS, headers=team.owner.headers)

        assert [item["id"] for item in r.json()["items"]] == [team.org.id]

    def test_the_admin_role_of_one_organization_is_unknown_to_another(
        self, client: TestClient, db: Db, team: Team, zed: Account, second: Org
    ) -> None:
        """Zed names Acme's admin role in his own organization: not found."""
        r = client.post(
            f"{second.url}/role-assignments",
            json={"user_id": team.member.id, "role_id": team.org.roles["admin"]},
            headers=zed.headers,
        )

        assert_problem(r, 404, "role_not_found")
        assert (
            db.scalar(
                "SELECT count(*) FROM org_role_assignments "
                "WHERE role_id = CAST(:r AS uuid)",
                r=team.org.roles["admin"],
            )
            == 1
        )

    def test_an_assignment_of_one_organization_cannot_be_revoked_through_another(
        self, client: TestClient, db: Db, team: Team, zed: Account, second: Org
    ) -> None:
        adam_assignment = str(
            db.scalar(
                "SELECT id FROM org_role_assignments "
                "WHERE principal_id = CAST(:u AS uuid) AND org_id = CAST(:o AS uuid)",
                u=team.admin.id,
                o=team.org.id,
            )
        )

        r = client.post(
            f"{second.url}/role-assignments/{adam_assignment}/revoke",
            json={},
            headers=zed.headers,
        )

        assert_problem(r, 404, "role_assignment_not_found")
        assert (
            db.scalar(
                "SELECT revoked_at FROM org_role_assignments "
                "WHERE id = CAST(:i AS uuid)",
                i=adam_assignment,
            )
            is None
        )

    def test_a_member_of_one_organization_is_not_found_in_another_one(
        self, client: TestClient, db: Db, team: Team, zed: Account, second: Org
    ) -> None:
        """Gus is Acme's guest only: Zed cannot remove him through his own."""
        r = client.delete(f"{second.url}/members/{team.guest.id}", headers=zed.headers)

        assert_problem(r, 404, "member_not_found")
        assert (
            db.scalar(
                "SELECT ended_at FROM memberships WHERE user_id = CAST(:u AS uuid) "
                "AND org_id = CAST(:o AS uuid)",
                u=team.guest.id,
                o=team.org.id,
            )
            is None
        )

    @pytest.mark.usefixtures("team")
    def test_the_members_list_shows_only_the_members_of_its_organization(
        self, client: TestClient, zed: Account, second: Org
    ) -> None:
        r = client.get(f"{second.url}/members", headers=zed.headers)

        usernames = {item["username"] for item in r.json()["items"]}
        assert usernames == {"zed", "adam", "mia"}


class TestRightsFollowTheDatabase:
    """The token carries no organization right: every request reads the tables."""

    @staticmethod
    def _members(client: TestClient, org: Org, who: Account) -> Response:
        return client.get(f"{org.url}/members", headers=who.headers)

    def test_the_end_of_a_membership_ends_every_right_on_the_next_request(
        self, client: TestClient, db: Db, team: Team
    ) -> None:
        assert self._members(client, team.org, team.admin).status_code == 200
        assert client.get(team.org.url, headers=team.admin.headers).status_code == 200

        db.execute(
            "UPDATE memberships SET ended_at = now() WHERE user_id = CAST(:u AS uuid)",
            u=team.admin.id,
        )

        for r in (
            self._members(client, team.org, team.admin),
            client.get(team.org.url, headers=team.admin.headers),
            client.get(
                f"{team.org.url}/members/me/permissions", headers=team.admin.headers
            ),
        ):
            assert_problem(r, 404, "organization_not_found")

    def test_the_end_of_a_membership_range_ends_every_right_without_a_new_login(
        self, client: TestClient, db: Db, team: Team
    ) -> None:
        db.execute(
            "UPDATE memberships SET "
            "valid = tstzrange(lower(valid), now() - interval '1 second', '[)') "
            "WHERE user_id = CAST(:u AS uuid)",
            u=team.member.id,
        )

        assert_problem(
            self._members(client, team.org, team.member), 404, "organization_not_found"
        )

    def test_a_role_assignment_that_is_revoked_stops_counting_on_the_next_request(
        self, client: TestClient, db: Db, team: Team
    ) -> None:
        assert self._members(client, team.org, team.admin).status_code == 200

        db.execute(
            "UPDATE org_role_assignments SET revoked_at = now() "
            "WHERE principal_id = CAST(:u AS uuid)",
            u=team.admin.id,
        )

        assert_problem(
            self._members(client, team.org, team.admin), 403, "permission_denied"
        )
        assert client.get(team.org.url, headers=team.admin.headers).status_code == 200

    def test_a_role_that_ended_by_its_range_stops_without_a_new_login(
        self, client: TestClient, db: Db, team: Team
    ) -> None:
        """Database clock: the range's end moves into the past under the same token."""
        db.execute(
            "UPDATE org_role_assignments "
            "SET valid = tstzrange(lower(valid), now() - interval '1 second', '[)') "
            "WHERE principal_id = CAST(:u AS uuid)",
            u=team.admin.id,
        )

        assert_problem(
            self._members(client, team.org, team.admin), 403, "permission_denied"
        )

    def test_a_scheduled_role_grants_nothing_until_it_starts(
        self, client: TestClient, db: Db, account: AccountFactory, team: Team
    ) -> None:
        sam = account("sam")
        insert_membership(db, team.org.id, sam.id)
        insert_org_role_assignment(
            db, team.org.id, team.org.roles["admin"], sam.id, starts="1 hour"
        )
        assert_problem(self._members(client, team.org, sam), 403, "permission_denied")

        db.execute(
            "UPDATE org_role_assignments "
            "SET valid = tstzrange(now() - interval '1 second', NULL, '[)') "
            "WHERE principal_id = CAST(:u AS uuid)",
            u=sam.id,
        )

        assert self._members(client, team.org, sam).status_code == 200

    @pytest.mark.parametrize(
        "shape",
        [
            ("-2 hours", "-1 hour", False),
            ("-1 hour", None, True),
            ("1 hour", None, False),
        ],
        ids=["ended", "revoked", "scheduled"],
    )
    def test_an_assignment_that_does_not_count_now_gives_no_permission(
        self,
        client: TestClient,
        db: Db,
        account: AccountFactory,
        team: Team,
        shape: tuple[str, str | None, bool],
    ) -> None:
        starts, ends, revoked = shape
        sam = account("sam")
        insert_membership(db, team.org.id, sam.id)
        insert_org_role_assignment(
            db,
            team.org.id,
            team.org.roles["owner"],
            sam.id,
            starts=starts,
            ends=ends,
            revoked=revoked,
        )

        r = client.get(f"{team.org.url}/members/me/permissions", headers=sam.headers)

        assert r.json() == {"roles": [], "groups": [], "permissions": []}

    def test_an_assignment_with_a_future_end_counts_until_then(
        self, client: TestClient, db: Db, account: AccountFactory, team: Team
    ) -> None:
        sam = account("sam")
        insert_membership(db, team.org.id, sam.id)
        insert_org_role_assignment(
            db, team.org.id, team.org.roles["admin"], sam.id, ends="1 hour"
        )

        assert self._members(client, team.org, sam).status_code == 200

    def test_the_roles_of_a_member_add_up(
        self, client: TestClient, db: Db, team: Team
    ) -> None:
        """A guest with a second, member role holds the member's permissions."""
        assert_problem(
            self._members(client, team.org, team.guest), 403, "permission_denied"
        )

        insert_org_role_assignment(
            db, team.org.id, team.org.roles["member"], team.guest.id
        )

        assert self._members(client, team.org, team.guest).status_code == 200
        permissions = client.get(
            f"{team.org.url}/members/me/permissions", headers=team.guest.headers
        ).json()
        assert sorted(permissions["roles"]) == sorted(
            [team.org.roles["guest"], team.org.roles["member"]]
        )

    def test_an_owner_whose_membership_ended_but_whose_assignment_stays_has_no_access(
        self, client: TestClient, db: Db, team: Team
    ) -> None:
        """The assignment alone grants nothing: the membership is the gate."""
        db.execute(
            "UPDATE memberships SET ended_at = now() WHERE user_id = CAST(:u AS uuid)",
            u=team.owner.id,
        )

        r = client.patch(
            team.org.url, json={"name": "Mine now"}, headers=team.owner.headers
        )

        assert_problem(r, 404, "organization_not_found")
        assert db.scalar("SELECT name FROM organizations") == "Acme"
