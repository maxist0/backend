"""The manifest aggregation: which modules, sidebar entries and tools a caller sees.

The permissions of the caller and the kill switches are the two inputs; both
are replaced at the file that uses them, so no database or runtime is needed.
The real permission lookup is covered through HTTP in
`tests/integration/modules/admin/`.
"""

import uuid
from collections.abc import Callable
from typing import cast

import pytest
from fastapi import APIRouter
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import (
    AdminContribution,
    AdminNavItem,
    Module,
    Permission,
    PlatformRole,
    Registry,
)
from app.core.registry import build_registry
from app.modules import MODULES
from app.modules.admin import service
from app.modules.admin.admin import AdminTool
from app.modules.admin.schemas import AdminManifestResponse
from tests.helpers import run_async

CALLER = uuid.UUID("0190aaaa-0000-7000-8000-000000000001")
NOTES_READ = "notes:item.read"
NOTES_WRITE = "notes:item.write"
GATED_READ = "gated:item.read"
CORE_READ = "core_like:item.read"
GRAFANA = AdminTool(key="grafana", label="Grafana", url="https://grafana.example.com")


def _permission(name: str) -> Permission:
    return Permission(name=name, scope="platform", description=name)


def _nav(label: str, permission: str) -> AdminNavItem:
    return AdminNavItem(
        label_key=f"admin.{label}",
        route=f"/admin/{label}",
        icon="shield",
        permission=permission,
    )


def _registry() -> Registry:
    """Four probe modules in a fixed order: `notes`, `plain`, `gated`, `core_like`."""
    return build_registry(
        [
            Module(
                name="notes",
                router=APIRouter(),
                permissions=(_permission(NOTES_READ), _permission(NOTES_WRITE)),
                admin=AdminContribution(
                    nav=(
                        _nav("notes.list", NOTES_READ),
                        _nav("notes.edit", NOTES_WRITE),
                    )
                ),
            ),
            Module(name="plain", router=APIRouter()),
            Module(
                name="gated",
                router=APIRouter(),
                permissions=(_permission(GATED_READ),),
                admin=AdminContribution(nav=(_nav("gated.list", GATED_READ),)),
            ),
            Module(
                name="core_like",
                router=APIRouter(),
                can_disable=False,
                permissions=(_permission(CORE_READ),),
                admin=AdminContribution(nav=(_nav("core.list", CORE_READ),)),
            ),
        ]
    )


type Manifest = Callable[..., AdminManifestResponse]


@pytest.fixture
def manifest(monkeypatch: pytest.MonkeyPatch) -> Manifest:
    """`admin_manifest(...)` with `held` permissions, `off` modules and `tools`."""

    def build(
        held: set[str],
        *,
        off: frozenset[str] = frozenset(),
        registry: Registry | None = None,
        tools: tuple[AdminTool, ...] = (),
    ) -> AdminManifestResponse:
        seen: list[uuid.UUID] = []

        async def fake_permissions(
            _db: AsyncSession, user_id: uuid.UUID, _registry: Registry
        ) -> frozenset[str]:
            seen.append(user_id)
            return frozenset(held)

        monkeypatch.setattr(
            "app.modules.admin.service.platform_permissions", fake_permissions
        )
        monkeypatch.setattr(
            "app.modules.admin.service.module_enabled", lambda name: name not in off
        )
        monkeypatch.setattr("app.modules.admin.service.TOOLS", tools)
        result = run_async(
            service.admin_manifest(
                cast("AsyncSession", None),
                registry or _registry(),
                CALLER,
            )
        )
        assert seen == [CALLER], "the permissions of the caller are read, once"
        return result

    return build


def _routes(result: AdminManifestResponse) -> list[str]:
    return [item.route for item in result.nav]


class TestNav:
    def test_lists_only_the_entries_the_caller_holds_the_permission_for(
        self, manifest: Manifest
    ) -> None:
        result = manifest({NOTES_READ, CORE_READ})

        assert _routes(result) == ["/admin/notes.list", "/admin/core.list"]

    def test_entries_follow_the_module_order_not_the_permission_order(
        self, manifest: Manifest
    ) -> None:
        result = manifest({CORE_READ, GATED_READ, NOTES_WRITE, NOTES_READ})

        assert _routes(result) == [
            "/admin/notes.list",
            "/admin/notes.edit",
            "/admin/gated.list",
            "/admin/core.list",
        ]

    def test_an_entry_carries_the_declared_fields(self, manifest: Manifest) -> None:
        [item] = manifest({NOTES_WRITE}).nav

        assert item.model_dump() == {
            "label_key": "admin.notes.edit",
            "route": "/admin/notes.edit",
            "icon": "shield",
            "permission": NOTES_WRITE,
            "badge": None,
        }

    def test_a_caller_without_any_permission_sees_no_entries(
        self, manifest: Manifest
    ) -> None:
        assert manifest(set()).nav == []

    def test_a_permission_nobody_declared_adds_nothing(
        self, manifest: Manifest
    ) -> None:
        assert manifest({"unknown:thing.read"}).nav == []

    def test_a_switched_off_module_contributes_no_entries_even_when_permitted(
        self, manifest: Manifest
    ) -> None:
        result = manifest(
            {NOTES_READ, NOTES_WRITE, GATED_READ, CORE_READ}, off=frozenset({"gated"})
        )

        assert _routes(result) == [
            "/admin/notes.list",
            "/admin/notes.edit",
            "/admin/core.list",
        ]


class TestModules:
    def test_lists_every_module_in_registration_order(self, manifest: Manifest) -> None:
        assert manifest(set()).modules == ["notes", "plain", "gated", "core_like"]

    def test_a_module_without_pages_is_still_listed(self, manifest: Manifest) -> None:
        assert "plain" in manifest(set()).modules

    def test_a_switched_off_module_drops_out(self, manifest: Manifest) -> None:
        result = manifest(set(), off=frozenset({"notes", "plain"}))

        assert result.modules == ["gated", "core_like"]

    def test_modules_do_not_depend_on_the_callers_permissions(
        self, manifest: Manifest
    ) -> None:
        assert manifest(set()).modules == manifest({NOTES_READ, GATED_READ}).modules


class TestTools:
    def test_the_holder_of_the_tool_permission_gets_the_declared_tools(
        self, manifest: Manifest
    ) -> None:
        [tool] = manifest({service.TOOL_READ}, tools=(GRAFANA,)).tools

        assert tool.model_dump() == {
            "key": "grafana",
            "label": "Grafana",
            "url": "https://grafana.example.com",
            "icon": "external-link",
        }

    def test_the_url_is_returned_as_declared(self, manifest: Manifest) -> None:
        tools = manifest(
            {service.TOOL_READ},
            tools=(
                GRAFANA,
                AdminTool(key="status", label="Status", url="http://x.test:8080/a?b=1"),
            ),
        ).tools

        assert [tool.url for tool in tools] == [
            "https://grafana.example.com",
            "http://x.test:8080/a?b=1",
        ]

    def test_tools_keep_the_declared_order(self, manifest: Manifest) -> None:
        declared = tuple(
            AdminTool(key=key, label=GRAFANA.label, url=GRAFANA.url)
            for key in ("zeta", "alpha", "mid")
        )

        tools = manifest({service.TOOL_READ}, tools=declared).tools

        assert [tool.key for tool in tools] == ["zeta", "alpha", "mid"]

    def test_without_the_tool_permission_there_are_no_tools(
        self, manifest: Manifest
    ) -> None:
        """Other permissions, even every other one, never unlock the tools."""
        everything_else = {NOTES_READ, NOTES_WRITE, GATED_READ, CORE_READ}

        assert manifest(everything_else, tools=(GRAFANA,)).tools == []

    def test_no_declared_tools_is_an_empty_list(self, manifest: Manifest) -> None:
        assert manifest({service.TOOL_READ}).tools == []

    def test_the_tool_permission_needs_no_other_permission(
        self, manifest: Manifest
    ) -> None:
        result = manifest({service.TOOL_READ}, tools=(GRAFANA,))

        assert len(result.tools) == 1
        assert result.nav == []


class TestRealModules:
    """The shipped modules' declarations, resolved like a role would."""

    def _registry(self) -> Registry:
        return build_registry(MODULES)

    def _held(self, role: PlatformRole) -> set[str]:
        return set(self._registry().platform_role_permissions[role])

    def test_support_sees_the_read_pages_and_no_integrations(
        self, manifest: Manifest
    ) -> None:
        result = manifest(
            self._held(PlatformRole.SUPPORT),
            registry=self._registry(),
            tools=(GRAFANA,),
        )

        assert "/admin" in _routes(result)
        assert "/admin/integrations" not in _routes(result)
        assert result.tools == []

    def test_admin_sees_the_integrations_entry_and_the_tools(
        self, manifest: Manifest
    ) -> None:
        result = manifest(
            self._held(PlatformRole.ADMIN),
            registry=self._registry(),
            tools=(GRAFANA,),
        )

        assert "/admin/integrations" in _routes(result)
        assert [tool.key for tool in result.tools] == ["grafana"]

    def test_superadmin_sees_every_declared_entry(self, manifest: Manifest) -> None:
        registry = self._registry()
        declared = [
            item.route
            for module in registry.modules
            if module.admin is not None
            for item in module.admin.nav
        ]

        result = manifest(self._held(PlatformRole.SUPERADMIN), registry=registry)

        assert _routes(result) == declared
        assert result.modules == [module.name for module in registry.modules]
