"""`GET /me` and `GET /catalogue`: what the admin frontend reads for a role matrix."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient

from tests.helpers import (
    PERMISSIONS_ADMIN,
    Db,
    bearer,
    forge_admin_access_token,
    insert_platform_role,
)
from tests.integration.modules.permissions.conftest import PersonFactory

ME = f"{PERMISSIONS_ADMIN}/me"
CATALOGUE = f"{PERMISSIONS_ADMIN}/catalogue"
# Any: the response body is untyped JSON.
type Catalogue = dict[str, Any]

READ = "permissions:platform_role.read"
ASSIGN = "permissions:platform_role.assign"
# Declared by the users module (its admin API).
USER_READ = "users:user.read"
USER_MANAGE = "users:user.manage"
# Declared by the organizations module (its admin view) and the audit module.
ORG_READ = "organizations:organization.read"
AUDIT_READ = "audit:event.read"
AUDIT_SUBJECT = "audit:subject.read"
AUDIT_PII = "audit:pii.read"
AUDIT_VERIFY = "audit:chain.verify"
# Declared by the config module (log levels, kill switches, flags, settings).
CONFIG_READ = "config:runtime.read"
CONFIG_MANAGE = "config:runtime.manage"
# Declared by the jobs module (background work).
JOBS_READ = "jobs:job.read"
JOBS_MANAGE = "jobs:job.manage"
# Declared by the admin module (its manifest).
DASHBOARD_READ = "admin:dashboard.read"
TOOL_READ = "admin:tool.read"
ALL = [
    DASHBOARD_READ,
    TOOL_READ,
    AUDIT_VERIFY,
    AUDIT_READ,
    AUDIT_PII,
    AUDIT_SUBJECT,
    CONFIG_MANAGE,
    CONFIG_READ,
    JOBS_MANAGE,
    JOBS_READ,
    ORG_READ,
    ASSIGN,
    READ,
    USER_MANAGE,
    USER_READ,
]


class TestMe:
    def test_a_user_without_a_role_gets_empty_lists(
        self, client: TestClient, person: PersonFactory
    ) -> None:
        nobody = person("nobody")

        r = client.get(ME, headers=bearer(nobody.token))

        assert r.status_code == 200, r.text
        assert r.json() == {"roles": [], "permissions": []}

    @pytest.mark.parametrize(
        ("role", "permissions"),
        [
            ("superadmin", ALL),
            ("admin", [p for p in ALL if p != ASSIGN]),
            (
                "support",
                [
                    DASHBOARD_READ,
                    AUDIT_READ,
                    CONFIG_READ,
                    JOBS_READ,
                    ORG_READ,
                    READ,
                    USER_READ,
                ],
            ),
        ],
    )
    def test_the_roles_and_the_permissions_they_hold_with_what_they_imply(
        self,
        client: TestClient,
        person: PersonFactory,
        role: str,
        permissions: list[str],
    ) -> None:
        holder = person("holder", role)

        r = client.get(ME, headers=bearer(holder.token))

        assert r.json() == {"roles": [role], "permissions": permissions}

    def test_several_roles_add_up_in_the_order_of_the_role_list(
        self, client: TestClient, db: Db, person: PersonFactory
    ) -> None:
        holder = person("holder", "support")
        insert_platform_role(db, holder.id, "admin")
        insert_platform_role(db, holder.id, "superadmin")

        r = client.get(ME, headers=bearer(holder.token))

        assert r.json()["roles"] == ["superadmin", "admin", "support"]
        assert r.json()["permissions"] == ALL

    @pytest.mark.parametrize(
        "shape",
        [
            ("1 hour", None, False),
            ("-2 hours", "-1 hour", False),
            ("-1 hour", None, True),
        ],
        ids=["scheduled", "ended", "revoked"],
    )
    def test_a_role_that_does_not_count_now_is_not_listed(
        self,
        client: TestClient,
        db: Db,
        person: PersonFactory,
        shape: tuple[str, str | None, bool],
    ) -> None:
        """`shape` is start, end (database intervals from now) and revoked."""
        starts, ends, revoked = shape
        holder = person("holder")
        insert_platform_role(
            db, holder.id, "superadmin", starts=starts, ends=ends, revoked=revoked
        )

        r = client.get(ME, headers=bearer(holder.token))

        assert r.json() == {"roles": [], "permissions": []}

    def test_a_stale_step_up_still_reads_its_own_roles(
        self, client: TestClient, person: PersonFactory
    ) -> None:
        """The frontend asks before it knows what the session may do."""
        holder = person("holder", "admin")
        stale = forge_admin_access_token(
            holder.id, auth_time=datetime.now(UTC) - timedelta(hours=1)
        )

        r = client.get(ME, headers=bearer(stale))

        assert r.status_code == 200, r.text
        assert r.json()["roles"] == ["admin"]

    def test_it_shows_only_the_caller_and_never_a_password_hash_or_token(
        self, client: TestClient, person: PersonFactory
    ) -> None:
        holder = person("holder", "admin")
        person("other", "superadmin")

        r = client.get(ME, headers=bearer(holder.token))

        assert set(r.json()) == {"roles", "permissions"}


class TestCatalogue:
    @pytest.fixture
    def catalogue(self, client: TestClient, person: PersonFactory) -> Catalogue:
        reader = person("reader", "support")
        r = client.get(CATALOGUE, headers=bearer(reader.token))
        assert r.status_code == 200, r.text
        body: Catalogue = r.json()
        return body

    def test_the_roles_come_in_the_order_of_the_role_list(
        self, catalogue: Catalogue
    ) -> None:
        assert catalogue["roles"] == ["superadmin", "admin", "support"]

    def test_it_lists_the_permissions_of_this_module_by_resource(
        self, catalogue: Catalogue
    ) -> None:
        [module] = [m for m in catalogue["modules"] if m["module"] == "permissions"]

        [resource] = module["resources"]
        assert resource["resource"] == "platform_role"
        assert [p["name"] for p in resource["permissions"]] == [ASSIGN, READ]

    def test_assign_is_sensitive_implies_read_and_belongs_to_the_superadmin(
        self, catalogue: Catalogue
    ) -> None:
        permissions = _by_name(catalogue)

        assert permissions[ASSIGN] == {
            "name": ASSIGN,
            "action": "assign",
            "description": permissions[ASSIGN]["description"],
            "implies": [READ],
            "own": False,
            "sensitive": True,
            "roles": ["superadmin"],
            "roles_own": [],
        }
        assert permissions[ASSIGN]["description"]

    def test_read_belongs_to_the_staff_roles_and_the_superadmin(
        self, catalogue: Catalogue
    ) -> None:
        permissions = _by_name(catalogue)

        assert permissions[READ]["roles"] == ["superadmin", "admin", "support"]
        assert permissions[READ]["sensitive"] is False
        assert permissions[READ]["implies"] == []

    def test_every_listed_name_is_a_platform_permission_of_a_registered_module(
        self, catalogue: Catalogue
    ) -> None:
        names = set(_by_name(catalogue))

        assert {READ, ASSIGN} <= names
        assert all(":" in name and "." in name.partition(":")[2] for name in names)
        assert not any(name.endswith(".own") for name in names)

    def test_a_second_request_gives_the_same_answer(
        self, client: TestClient, person: PersonFactory
    ) -> None:
        reader = person("reader", "support")

        first = client.get(CATALOGUE, headers=bearer(reader.token)).json()
        second = client.get(CATALOGUE, headers=bearer(reader.token)).json()

        assert first == second


def _by_name(catalogue: Catalogue) -> dict[str, Catalogue]:
    return {
        p["name"]: p
        for m in catalogue["modules"]
        for r in m["resources"]
        for p in r["permissions"]
    }
