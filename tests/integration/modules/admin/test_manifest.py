"""`GET /api/v1/admin/manifest`: what the admin panel shows the caller.

The route needs an admin access token (`admin_access`, ADR 0021) and no
permission: every admin sees the manifest, and it holds only what their
platform permissions allow. The permissions are read from PostgreSQL on every
request, so a role granted or revoked shows at once.
"""

from datetime import UTC, datetime, timedelta

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient
from httpx2 import Response

from app import main
from app.core import AdminContribution, AdminNavItem, Module, Permission
from app.core.registry import kill_switch_name
from app.core.runtime import installed_registry
from app.modules import MODULES
from tests.helpers import (
    Db,
    assert_problem,
    bearer,
    forge_admin_access_token,
    forge_mfa_access_token,
    insert_platform_role,
)
from tests.integration.modules.admin.conftest import (
    GRAFANA,
    STATUS,
    PersonFactory,
    SwitchOff,
    ToolsFactory,
)

MANIFEST = "/api/v1/admin/manifest"

ALL_MODULES = [module.name for module in MODULES]
SUPERADMIN_NAV = [
    "/admin/users",
    "/admin/permissions/platform-roles",
    "/admin/audit",
    "/admin/audit/verification",
    "/admin/config/modules",
    "/admin/config/flags",
    "/admin/jobs",
    "/admin/jobs/runs",
    "/admin/jobs/dead-letters",
    "/admin/jobs/schedules",
    "/admin/jobs/manual",
    "/admin/jobs/tasks",
    "/admin",
    "/admin/integrations",
]
SUPPORT_NAV = [route for route in SUPERADMIN_NAV if route != "/admin/integrations"]


def _get(client: TestClient, token: str | None) -> Response:
    return client.get(MANIFEST, headers=bearer(token) if token else {})


def _routes(r: Response) -> list[str]:
    return [item["route"] for item in r.json()["nav"]]


class TestContent:
    def test_a_superadmin_sees_every_module_every_entry_and_every_tool(
        self, client: TestClient, person: PersonFactory, configure_tools: ToolsFactory
    ) -> None:
        configure_tools([GRAFANA, STATUS])
        root = person("root", "superadmin")

        r = _get(client, root.token)

        assert r.status_code == 200, r.text
        body = r.json()
        assert set(body) == {"modules", "nav", "tools"}
        assert body["modules"] == ALL_MODULES
        assert _routes(r) == SUPERADMIN_NAV
        assert body["tools"] == [
            {
                "key": "grafana",
                "label": "Grafana",
                "url": "http://localhost:3000",
                "icon": "logo-grafana",
            },
            {
                "key": "status",
                "label": "Status page",
                "url": "https://status.example.com",
                "icon": "external-link",
            },
        ]

    def test_a_nav_entry_names_its_label_icon_and_permission(
        self, client: TestClient, person: PersonFactory
    ) -> None:
        root = person("root", "superadmin")

        nav = _get(client, root.token).json()["nav"]

        assert all(
            set(item) == {"label_key", "route", "icon", "permission", "badge"}
            for item in nav
        )
        assert all(item["icon"] for item in nav)
        users = next(item for item in nav if item["route"] == "/admin/users")
        assert users["label_key"] == "admin.users.users"
        assert users["permission"] == "users:user.read"

    def test_support_sees_its_pages_but_no_tools(
        self, client: TestClient, person: PersonFactory, configure_tools: ToolsFactory
    ) -> None:
        configure_tools([GRAFANA])
        agent = person("agent", "support")

        r = _get(client, agent.token)

        assert r.status_code == 200, r.text
        assert _routes(r) == SUPPORT_NAV
        assert r.json()["tools"] == []
        assert r.json()["modules"] == ALL_MODULES

    def test_an_admin_sees_the_integrations_entry_and_the_tools(
        self, client: TestClient, person: PersonFactory, configure_tools: ToolsFactory
    ) -> None:
        configure_tools([GRAFANA])
        boss = person("boss", "admin")

        r = _get(client, boss.token)

        assert "/admin/integrations" in _routes(r)
        assert [tool["key"] for tool in r.json()["tools"]] == ["grafana"]

    def test_an_admin_without_configured_tools_gets_an_empty_list(
        self, client: TestClient, person: PersonFactory
    ) -> None:
        boss = person("boss", "admin")

        assert _get(client, boss.token).json()["tools"] == []

    def test_an_account_without_a_role_sees_modules_but_no_entries_or_tools(
        self, client: TestClient, person: PersonFactory, configure_tools: ToolsFactory
    ) -> None:
        configure_tools([GRAFANA])
        nobody = person("nobody")

        r = _get(client, nobody.token)

        assert r.status_code == 200, r.text
        assert r.json() == {"modules": ALL_MODULES, "nav": [], "tools": []}

    def test_each_caller_gets_their_own_answer(
        self, client: TestClient, person: PersonFactory, configure_tools: ToolsFactory
    ) -> None:
        """Two callers, interleaved: nothing of one leaks into the other."""
        configure_tools([GRAFANA])
        root = person("root", "superadmin")
        agent = person("agent", "support")

        first = _get(client, root.token)
        second = _get(client, agent.token)
        third = _get(client, root.token)

        assert (len(first.json()["tools"]), len(second.json()["tools"])) == (1, 0)
        assert first.json() == third.json()
        assert _routes(second) == SUPPORT_NAV


class TestFreshness:
    def test_a_revoked_role_takes_effect_on_the_next_request(
        self, client: TestClient, db: Db, person: PersonFactory
    ) -> None:
        agent = person("agent", "support")
        assert _routes(_get(client, agent.token)) == SUPPORT_NAV

        db.execute("UPDATE platform_role_assignments SET revoked_at = now()")

        r = _get(client, agent.token)
        assert r.status_code == 200, r.text
        assert r.json()["nav"] == []

    def test_a_role_granted_later_takes_effect_on_the_next_request(
        self, client: TestClient, db: Db, person: PersonFactory
    ) -> None:
        nobody = person("nobody")
        assert _get(client, nobody.token).json()["nav"] == []

        insert_platform_role(db, nobody.id, "support")

        assert _routes(_get(client, nobody.token)) == SUPPORT_NAV

    def test_the_tools_follow_the_role_too(
        self,
        client: TestClient,
        db: Db,
        person: PersonFactory,
        configure_tools: ToolsFactory,
    ) -> None:
        configure_tools([GRAFANA])
        boss = person("boss", "admin")
        assert len(_get(client, boss.token).json()["tools"]) == 1

        db.execute("UPDATE platform_role_assignments SET revoked_at = now()")

        assert _get(client, boss.token).json()["tools"] == []


def _probe_module() -> Module:
    """A module with an admin page that can be switched off; no built-in one is."""
    return Module(
        name="notes",
        router=APIRouter(prefix="/notes-probe"),
        permissions=(
            Permission(
                name="notes:notes.read",
                scope="platform",
                description="Read notes",
                default_roles=("admin",),
            ),
        ),
        admin=AdminContribution(
            nav=(
                AdminNavItem(
                    label_key="admin.notes",
                    route="/admin/notes",
                    icon="file",
                    permission="notes:notes.read",
                ),
            )
        ),
    )


class TestKillSwitch:
    @pytest.fixture
    def _probe(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(main, "MODULES", (*MODULES, _probe_module()))

    @pytest.fixture
    def app(self, _probe: None, app: FastAPI) -> FastAPI:
        """The app with the probe module `notes` registered last."""
        return app

    def test_a_module_that_is_switched_off_leaves_modules_and_nav(
        self, client: TestClient, person: PersonFactory, switch_off: SwitchOff
    ) -> None:
        root = person("root", "superadmin")
        before = _get(client, root.token)
        assert "notes" in before.json()["modules"]
        assert "/admin/notes" in _routes(before)

        switch_off("notes")

        r = _get(client, root.token)
        assert r.status_code == 200, r.text
        assert r.json()["modules"] == ALL_MODULES
        assert _routes(r) == SUPERADMIN_NAV

    def test_a_module_without_pages_leaves_modules_only(
        self, client: TestClient, person: PersonFactory, switch_off: SwitchOff
    ) -> None:
        root = person("root", "superadmin")
        before = _routes(_get(client, root.token))

        switch_off("organizations")

        r = _get(client, root.token)
        assert "organizations" not in r.json()["modules"]
        assert _routes(r) == before

    def test_the_admin_module_has_no_kill_switch(
        self, client: TestClient, person: PersonFactory
    ) -> None:
        """Without it the panel has no manifest, so it cannot be switched off."""
        root = person("root", "superadmin")

        assert kill_switch_name("admin") not in installed_registry().kill_switches
        assert "admin" in _get(client, root.token).json()["modules"]


class TestAuthentication:
    def test_no_token_is_refused(self, client: TestClient) -> None:
        r = _get(client, None)

        assert_problem(r, 401, "unauthorized")
        assert r.headers["content-type"] == "application/problem+json"
        assert r.headers["www-authenticate"].startswith("Bearer")
        assert r.json()["request_id"] == r.headers["x-request-id"]

    @pytest.mark.parametrize("token", ["garbage", "a.b.c"])
    def test_an_invalid_token_is_refused(self, client: TestClient, token: str) -> None:
        assert_problem(_get(client, token), 401, "unauthorized")

    def test_an_expired_token_is_refused_even_for_a_superadmin(
        self, client: TestClient, person: PersonFactory
    ) -> None:
        root = person("root", "superadmin")
        past = datetime.now(UTC) - timedelta(hours=1)
        token = forge_admin_access_token(
            root.id, iat=past, nbf=past, exp=past + timedelta(minutes=5)
        )

        assert_problem(_get(client, token), 401, "unauthorized")

    def test_a_public_token_is_refused_even_for_a_superadmin(
        self, client: TestClient, person: PersonFactory
    ) -> None:
        """The audience is checked first: a public token never reaches the route."""
        root = person("root", "superadmin")

        r = _get(client, forge_mfa_access_token(root.id))

        assert_problem(r, 401, "unauthorized")
        assert r.headers["www-authenticate"].startswith("Bearer")
        assert "modules" not in r.text

    def test_a_token_without_a_second_factor_is_refused(
        self, client: TestClient, person: PersonFactory
    ) -> None:
        root = person("root", "superadmin")
        token = forge_admin_access_token(root.id, amr=["pwd"])

        assert_problem(_get(client, token), 401, "unauthorized")

    def test_a_forced_password_change_blocks_the_manifest(
        self, client: TestClient, db: Db, person: PersonFactory
    ) -> None:
        root = person("root", "superadmin")
        db.execute("UPDATE users SET password_change_required = true")

        r = _get(client, root.token)

        assert_problem(r, 403, "password_change_required")
        assert "modules" not in r.text

    def test_an_error_body_holds_no_manifest_data(
        self, client: TestClient, configure_tools: ToolsFactory
    ) -> None:
        configure_tools([GRAFANA])

        r = _get(client, None)

        assert "localhost:3000" not in r.text
        assert "grafana" not in r.text.lower()


class TestRequest:
    def test_a_manifest_is_read_only(
        self, client: TestClient, person: PersonFactory
    ) -> None:
        root = person("root", "superadmin")

        r = client.post(MANIFEST, headers=bearer(root.token), json={})

        assert r.status_code == 405, r.text

    def test_the_answer_carries_a_request_id(
        self, client: TestClient, person: PersonFactory
    ) -> None:
        root = person("root", "superadmin")

        r = _get(client, root.token)

        assert r.headers["x-request-id"]
