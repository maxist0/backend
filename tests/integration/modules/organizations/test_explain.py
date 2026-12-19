"""`GET /orgs/{org_id}/members/{user_id}/permissions/explain`.

The answer lists every source of a permission for an active member now: a role
assigned to the member, a role of one of their groups, or the owner role. `via`
names the role's own permissions that give it (the permission itself, or one
that implies it). Needs `organizations:role.read`; the access matrix in
`test_access.py` covers the guards.
"""

from collections.abc import Callable
from typing import Any

import pytest
from fastapi.testclient import TestClient
from httpx2 import Response

from tests.helpers import Db, assert_problem, insert_membership
from tests.integration.modules.organizations.conftest import (
    Account,
    AccountFactory,
    GroupFunction,
    RoleFunction,
    Team,
)

ROLE_READ = "organizations:role.read"
ROLE_ASSIGN = "organizations:role.assign"
ROLE_MANAGE = "organizations:role.manage"
INVITE = "organizations:member.invite"
# Any: response bodies are untyped JSON.
type Body = dict[str, Any]
type Give = Callable[..., str]


def _explain(
    client: TestClient,
    team: Team,
    user_id: str,
    permission: str | None,
    caller: Account | None = None,
) -> Response:
    params = {} if permission is None else {"permission": permission}
    return client.get(
        f"{team.org.url}/members/{user_id}/permissions/explain",
        params=params,
        headers=(caller or team.member).headers,
    )


class TestSources:
    def test_an_owner_holds_it_by_ownership(
        self, client: TestClient, team: Team
    ) -> None:
        r = _explain(client, team, team.owner.id, ROLE_ASSIGN)

        assert r.status_code == 200, r.text
        assert r.json() == {
            "user_id": team.owner.id,
            "permission": ROLE_ASSIGN,
            "granted": True,
            "sources": [
                {
                    "kind": "ownership",
                    "role_id": team.org.roles["owner"],
                    "group_id": None,
                    "via": [],
                }
            ],
        }

    def test_a_default_role_names_every_declaration_that_gives_it(
        self, client: TestClient, team: Team
    ) -> None:
        body: Body = _explain(client, team, team.admin.id, ROLE_READ).json()

        [source] = body["sources"]
        assert (source["kind"], source["role_id"]) == ("role", team.org.roles["admin"])
        assert source["via"] == sorted([INVITE, ROLE_ASSIGN, ROLE_MANAGE, ROLE_READ])

    def test_a_role_through_a_group_names_the_group_and_the_implying_permission(
        self,
        client: TestClient,
        team: Team,
        group: GroupFunction,
        custom_role: RoleFunction,
        give: Give,
    ) -> None:
        role_id = custom_role("Assigner", ROLE_ASSIGN)
        group_id = group("Crew", team.guest)
        give(role_id, group_id, group=True)
        give(role_id, team.guest.id)

        body: Body = _explain(client, team, team.guest.id, ROLE_READ).json()

        assert body["granted"] is True
        assert sorted(body["sources"], key=lambda s: s["kind"]) == [
            {
                "kind": "group_role",
                "role_id": role_id,
                "group_id": group_id,
                "via": [ROLE_ASSIGN],
            },
            {
                "kind": "role",
                "role_id": role_id,
                "group_id": None,
                "via": [ROLE_ASSIGN],
            },
        ]

    def test_a_permission_nobody_gives_is_not_granted(
        self, client: TestClient, team: Team
    ) -> None:
        body: Body = _explain(client, team, team.member.id, ROLE_ASSIGN).json()

        assert (body["granted"], body["sources"]) == (False, [])

    def test_a_group_whose_membership_is_removed_is_no_source(
        self,
        client: TestClient,
        db: Db,
        team: Team,
        group: GroupFunction,
        custom_role: RoleFunction,
        give: Give,
    ) -> None:
        group_id = group("Crew", team.guest)
        give(custom_role("Inviter", INVITE), group_id, group=True)
        db.execute(
            "UPDATE org_group_members SET removed_at = now() "
            "WHERE group_id = CAST(:g AS uuid)",
            g=group_id,
        )

        assert _explain(client, team, team.guest.id, INVITE).json()["granted"] is False


class TestRefusals:
    @pytest.mark.parametrize(
        "permission", ["nobody:thing.use", "permissions:platform_role.read"]
    )
    def test_an_unknown_or_platform_permission_is_a_400(
        self, client: TestClient, team: Team, permission: str
    ) -> None:
        assert_problem(
            _explain(client, team, team.admin.id, permission), 400, "unknown_permission"
        )

    @pytest.mark.parametrize("permission", [None, "", "p" * 129])
    def test_a_missing_or_out_of_bounds_permission_is_a_422(
        self, client: TestClient, team: Team, permission: str | None
    ) -> None:
        assert_problem(
            _explain(client, team, team.admin.id, permission), 422, "validation_error"
        )

    def test_someone_who_is_no_active_member_is_a_404(
        self, client: TestClient, db: Db, account: AccountFactory, team: Team
    ) -> None:
        former = account("former")
        insert_membership(db, team.org.id, former.id, ended=True)

        for user_id in (team.outsider.id, former.id):
            assert_problem(
                _explain(client, team, user_id, ROLE_READ), 404, "member_not_found"
            )
