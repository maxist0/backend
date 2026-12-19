"""The roles of an organization, the permission catalogue, and `members/me/permissions`.

What the default roles hold comes from the module's declarations
(`default_roles` of each `Permission`; the owner holds every organization
permission, a permission implies what it lists).
"""

import uuid
from typing import Any

import pytest
from fastapi.testclient import TestClient

from tests.helpers import Db, assert_problem, insert_membership
from tests.integration.modules.organizations.conftest import (
    AccountFactory,
    JoinFunction,
    OrgFactory,
    Team,
)

UPDATE = "organizations:organization.update"
MEMBER_READ = "organizations:member.read"
MEMBER_REMOVE = "organizations:member.remove"
ROLE_READ = "organizations:role.read"
ROLE_ASSIGN = "organizations:role.assign"
INVITE = "organizations:member.invite"
ROLE_MANAGE = "organizations:role.manage"
GROUP_READ = "organizations:group.read"
GROUP_MANAGE = "organizations:group.manage"

EVERYTHING = sorted(
    [
        UPDATE,
        MEMBER_READ,
        MEMBER_REMOVE,
        ROLE_READ,
        ROLE_ASSIGN,
        INVITE,
        ROLE_MANAGE,
        GROUP_READ,
        GROUP_MANAGE,
    ]
)
HELD = {
    "owner": EVERYTHING,
    "admin": EVERYTHING,
    "member": sorted([MEMBER_READ, ROLE_READ, GROUP_READ]),
    "guest": [],
}
# Any: response bodies are untyped JSON.
type Body = dict[str, Any]


class TestRoles:
    def test_the_four_default_roles_come_first_with_what_each_holds(
        self, client: TestClient, team: Team
    ) -> None:
        r = client.get(f"{team.org.url}/roles", headers=team.member.headers)

        assert r.status_code == 200, r.text
        roles: list[Body] = r.json()
        assert [role["key"] for role in roles] == ["owner", "admin", "member", "guest"]
        assert [role["id"] for role in roles] == [
            team.org.roles[key] for key in ("owner", "admin", "member", "guest")
        ]
        assert {role["key"]: role["permissions"] for role in roles} == HELD
        for role in roles:
            assert set(role) == {
                "id",
                "key",
                "name",
                "description",
                "builtin",
                "max_holders",
                "permissions",
                "ticked_permissions",
            }
            assert role["builtin"] is True
            assert role["ticked_permissions"] is None
            assert role["name"]

    def test_the_default_roles_are_the_same_in_every_organization(
        self,
        client: TestClient,
        account: AccountFactory,
        found_org: OrgFactory,
        team: Team,
    ) -> None:
        zed = account("zed")
        other = found_org(zed, "Zeds")

        mine = client.get(f"{team.org.url}/roles", headers=team.owner.headers).json()
        theirs = client.get(f"{other.url}/roles", headers=zed.headers).json()

        assert [(r["key"], r["permissions"]) for r in mine] == [
            (r["key"], r["permissions"]) for r in theirs
        ]
        assert {r["id"] for r in mine}.isdisjoint({r["id"] for r in theirs})

    def test_a_custom_role_is_listed_without_a_key_and_a_deleted_one_is_not(
        self, client: TestClient, db: Db, team: Team
    ) -> None:
        db.execute(
            "INSERT INTO org_roles (id, org_id, name, description) "
            "VALUES (gen_random_uuid(), CAST(:o AS uuid), 'Auditor', 'reads')",
            o=team.org.id,
        )
        db.execute(
            "INSERT INTO org_roles (id, org_id, name, deleted_at) "
            "VALUES (gen_random_uuid(), CAST(:o AS uuid), 'Gone', now())",
            o=team.org.id,
        )

        roles: list[Body] = client.get(
            f"{team.org.url}/roles", headers=team.owner.headers
        ).json()

        assert [role["name"] for role in roles][-1] == "Auditor"
        assert "Gone" not in [role["name"] for role in roles]
        auditor = roles[-1]
        assert (auditor["key"], auditor["builtin"], auditor["description"]) == (
            None,
            False,
            "reads",
        )
        assert auditor["permissions"] == []

    def test_the_roles_of_another_organization_are_never_listed(
        self,
        client: TestClient,
        account: AccountFactory,
        found_org: OrgFactory,
        join: JoinFunction,
        team: Team,
    ) -> None:
        other = found_org(account("zed"), "Zeds")
        join(other, team.admin, "member")

        roles = client.get(f"{team.org.url}/roles", headers=team.admin.headers).json()

        assert {role["id"] for role in roles} == set(team.org.roles.values())


class TestCatalogue:
    @pytest.fixture
    def catalogue(self, client: TestClient, team: Team) -> Body:
        r = client.get(
            f"{team.org.url}/permissions/catalogue", headers=team.member.headers
        )
        assert r.status_code == 200, r.text
        body: Body = r.json()
        return body

    @staticmethod
    def _by_name(catalogue: Body) -> dict[str, Body]:
        return {
            p["name"]: p
            for m in catalogue["modules"]
            for r in m["resources"]
            for p in r["permissions"]
        }

    def test_the_columns_are_the_organization_roles_in_order(
        self, catalogue: Body
    ) -> None:
        assert catalogue["roles"] == ["owner", "admin", "member", "guest"]

    def test_it_lists_the_organization_permissions_and_no_platform_permission(
        self, catalogue: Body
    ) -> None:
        assert [m["module"] for m in catalogue["modules"]] == ["organizations"]
        assert sorted(self._by_name(catalogue)) == EVERYTHING
        assert not any(
            name.startswith("permissions:") for name in self._by_name(catalogue)
        )

    def test_each_permission_names_the_default_roles_that_hold_it(
        self, catalogue: Body
    ) -> None:
        permissions = self._by_name(catalogue)

        assert {name: p["roles"] for name, p in permissions.items()} == {
            UPDATE: ["owner", "admin"],
            MEMBER_READ: ["owner", "admin", "member"],
            MEMBER_REMOVE: ["owner", "admin"],
            ROLE_READ: ["owner", "admin", "member"],
            ROLE_ASSIGN: ["owner", "admin"],
            INVITE: ["owner", "admin"],
            ROLE_MANAGE: ["owner", "admin"],
            GROUP_READ: ["owner", "admin", "member"],
            GROUP_MANAGE: ["owner", "admin"],
        }
        assert all(
            p["roles_own"] == [] and p["own"] is False for p in permissions.values()
        )

    def test_the_sensitive_ones_and_what_they_imply(self, catalogue: Body) -> None:
        permissions = self._by_name(catalogue)

        assert {name for name, p in permissions.items() if p["sensitive"]} == {
            MEMBER_REMOVE,
            ROLE_ASSIGN,
            ROLE_MANAGE,
            GROUP_MANAGE,
        }
        assert permissions[MEMBER_REMOVE]["implies"] == [MEMBER_READ]
        assert permissions[ROLE_MANAGE]["implies"] == [ROLE_READ]
        assert permissions[GROUP_MANAGE]["implies"] == [GROUP_READ]
        assert permissions[ROLE_ASSIGN]["implies"] == [ROLE_READ]
        assert sorted(permissions[INVITE]["implies"]) == [MEMBER_READ, ROLE_READ]
        assert permissions[UPDATE]["implies"] == []
        assert all(p["description"] for p in permissions.values())

    def test_it_groups_by_resource(self, catalogue: Body) -> None:
        [module] = catalogue["modules"]

        assert {
            r["resource"]: [p["action"] for p in r["permissions"]]
            for r in module["resources"]
        } == {
            "organization": ["update"],
            "group": ["manage", "read"],
            "member": ["invite", "read", "remove"],
            "role": ["assign", "manage", "read"],
        }


class TestMyPermissions:
    @pytest.mark.parametrize("role", ["owner", "admin", "member", "guest"])
    def test_the_caller_gets_the_role_and_the_permissions_it_holds(
        self, client: TestClient, team: Team, role: str
    ) -> None:
        caller = getattr(team, role)

        r = client.get(f"{team.org.url}/members/me/permissions", headers=caller.headers)

        assert r.status_code == 200, r.text
        assert r.json() == {
            "roles": [team.org.roles[role]],
            "groups": [],
            "permissions": HELD[role],
        }

    def test_a_member_without_a_role_holds_nothing(
        self, client: TestClient, db: Db, account: AccountFactory, team: Team
    ) -> None:
        plain = account("plain")
        insert_membership(db, team.org.id, plain.id)

        r = client.get(f"{team.org.url}/members/me/permissions", headers=plain.headers)

        assert r.json() == {"roles": [], "groups": [], "permissions": []}

    def test_the_answer_is_about_the_caller_in_this_organization_only(
        self,
        client: TestClient,
        account: AccountFactory,
        found_org: OrgFactory,
        join: JoinFunction,
        team: Team,
    ) -> None:
        other = found_org(account("zed"), "Zeds")
        join(other, team.admin, "guest")

        here = client.get(
            f"{team.org.url}/members/me/permissions", headers=team.admin.headers
        )
        there = client.get(
            f"{other.url}/members/me/permissions", headers=team.admin.headers
        )

        assert here.json()["permissions"] == EVERYTHING
        assert there.json() == {
            "roles": [other.roles["guest"]],
            "groups": [],
            "permissions": [],
        }

    def test_a_non_member_is_told_the_organization_does_not_exist(
        self, client: TestClient, team: Team
    ) -> None:
        r = client.get(
            f"{team.org.url}/members/me/permissions", headers=team.outsider.headers
        )

        assert_problem(r, 404, "organization_not_found")

    def test_an_unknown_organization_is_the_same_404(
        self, client: TestClient, team: Team
    ) -> None:
        r = client.get(
            f"/api/v1/orgs/{uuid.uuid4()}/members/me/permissions",
            headers=team.owner.headers,
        )

        assert_problem(r, 404, "organization_not_found")
