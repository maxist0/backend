"""Permission declarations: registry rules, closure, role matrices, route check.

`build_registry` refuses a broken declaration at startup; `create_app()` refuses a
route that checks a permission nobody declared. The catalogue and the checks at
request time are tested in `tests/integration/modules/permissions/`.
"""

import re
from collections import deque
from typing import Annotated

import pytest
from fastapi import APIRouter, Depends, FastAPI
from hypothesis import given
from hypothesis import strategies as st

from app import main
from app.core import (
    OWN_SUFFIX,
    Module,
    OrgRole,
    Permission,
    PermissionScope,
    PlatformRole,
)
from app.core.registry import (
    Registry,
    RegistryError,
    build_registry,
    check_route_permissions,
)
from app.modules import MODULES
from app.modules.users import require_platform_permission
from tests.helpers import SettingsFactory

READ = "notes:note.read"
WRITE = "notes:note.write"


def _perm(
    name: str,
    *,
    scope: PermissionScope = "platform",
    implies: tuple[str, ...] = (),
    own: bool = False,
    sensitive: bool = False,
    default_roles: tuple[str, ...] = (),
    default_roles_own: tuple[str, ...] = (),
) -> Permission:
    return Permission(
        name=name,
        scope=scope,
        description="probe",
        implies=implies,
        own=own,
        sensitive=sensitive,
        default_roles=default_roles,
        default_roles_own=default_roles_own,
    )


def _module(
    name: str, *permissions: Permission, router: APIRouter | None = None
) -> Module:
    return Module(name=name, router=router or APIRouter(), permissions=permissions)


def _registry(*permissions: Permission, module: str = "notes") -> Registry:
    return build_registry([_module(module, *permissions)])


class TestFieldRules:
    @pytest.mark.parametrize(
        "name",
        ["notes:note", "notes:.read", "notes:note."],
        ids=["no-dot", "no-resource", "no-action"],
    )
    def test_a_name_needs_resource_and_action(self, name: str) -> None:
        with pytest.raises(
            RegistryError, match=re.escape("<module>:<resource>.<action>")
        ):
            _registry(_perm(name))

    def test_an_action_may_hold_further_dots(self) -> None:
        registry = _registry(_perm("notes:note.read.all"))

        assert "notes:note.read.all" in registry.permissions

    def test_own_is_for_organization_permissions_only(self) -> None:
        with pytest.raises(RegistryError, match="only organization permissions"):
            _registry(_perm(READ, scope="platform", own=True))

    def test_default_roles_own_needs_an_own_variant(self) -> None:
        with pytest.raises(RegistryError, match="has no own variant"):
            _registry(_perm(READ, scope="organization", default_roles_own=("member",)))

    @pytest.mark.parametrize(
        ("scope", "role"),
        [
            ("platform", "wizard"),
            ("organization", "wizard"),
            ("platform", "member"),
            ("organization", "support"),
        ],
        ids=[
            "unknown-platform",
            "unknown-org",
            "org-role-on-platform",
            "platform-role-on-org",
        ],
    )
    def test_a_default_role_must_exist_in_the_scope(
        self, scope: PermissionScope, role: str
    ) -> None:
        with pytest.raises(RegistryError, match=f"names the role '{role}'"):
            _registry(_perm(READ, scope=scope, default_roles=(role,)))

    @pytest.mark.parametrize(
        ("scope", "role", "field"),
        [
            ("platform", "superadmin", "default_roles"),
            ("organization", "owner", "default_roles"),
            ("organization", "owner", "default_roles_own"),
        ],
    )
    def test_the_role_with_every_permission_is_never_named(
        self, scope: PermissionScope, role: str, field: str
    ) -> None:
        """It holds every permission of its scope anyway, those of later modules too."""
        with pytest.raises(RegistryError, match=f"names the role '{role}'"):
            _registry(
                _perm(
                    READ,
                    scope=scope,
                    own=scope == "organization",
                    default_roles=(role,) if field == "default_roles" else (),
                    default_roles_own=(role,) if field == "default_roles_own" else (),
                )
            )

    def test_a_role_in_both_lists(self) -> None:
        with pytest.raises(RegistryError, match="both default_roles and"):
            _registry(
                _perm(
                    READ,
                    scope="organization",
                    own=True,
                    default_roles=("member",),
                    default_roles_own=("member",),
                )
            )

    def test_a_declared_name_that_is_a_generated_own_variant(self) -> None:
        with pytest.raises(RegistryError, match=r"declared twice.*own variant"):
            _registry(
                _perm(READ, scope="organization", own=True),
                _perm(f"{READ}{OWN_SUFFIX}", scope="organization"),
            )


class TestImplies:
    def test_an_undeclared_target(self) -> None:
        with pytest.raises(RegistryError, match="implies the undeclared"):
            _registry(_perm(WRITE, implies=(READ,)))

    def test_a_target_of_another_module(self) -> None:
        with pytest.raises(RegistryError, match="only permissions of its own module"):
            build_registry(
                [
                    _module("files", _perm("files:file.read")),
                    _module("notes", _perm(READ, implies=("files:file.read",))),
                ]
            )

    def test_a_target_of_the_other_scope(self) -> None:
        with pytest.raises(RegistryError, match="only permissions of its own module"):
            _registry(_perm(READ, scope="organization"), _perm(WRITE, implies=(READ,)))

    def test_a_cycle(self) -> None:
        with pytest.raises(RegistryError, match=r"in a cycle: .*->.*->"):
            _registry(_perm(READ, implies=(WRITE,)), _perm(WRITE, implies=(READ,)))

    def test_a_permission_that_implies_itself(self) -> None:
        with pytest.raises(RegistryError, match=re.escape(f"cycle: {READ} -> {READ}")):
            _registry(_perm(READ, implies=(READ,)))

    def test_a_longer_cycle_names_its_members(self) -> None:
        a, b, c = "notes:a.act", "notes:b.act", "notes:c.act"

        with pytest.raises(RegistryError, match="cycle") as raised:
            _registry(
                _perm(a, implies=(b,)), _perm(b, implies=(c,)), _perm(c, implies=(a,))
            )

        assert all(name in str(raised.value) for name in (a, b, c))

    def test_a_diamond_is_no_cycle(self) -> None:
        top, left, right, base = (f"notes:{n}.act" for n in "tlrb")

        registry = _registry(
            _perm(top, implies=(left, right)),
            _perm(left, implies=(base,)),
            _perm(right, implies=(base,)),
            _perm(base),
        )

        assert registry.permission_closure[top] == {top, left, right, base}


class TestClosure:
    def test_a_permission_holds_itself_and_what_it_implies_transitively(self) -> None:
        a, b, c = "notes:a.act", "notes:b.act", "notes:c.act"

        registry = _registry(_perm(a, implies=(b,)), _perm(b, implies=(c,)), _perm(c))

        assert registry.permission_closure[a] == {a, b, c}
        assert registry.permission_closure[b] == {b, c}
        assert registry.permission_closure[c] == {c}

    def test_an_own_variant_is_generated_and_implied_by_its_base(self) -> None:
        registry = _registry(
            _perm(READ, scope="organization", own=True, sensitive=True)
        )

        own = registry.permissions[f"{READ}{OWN_SUFFIX}"]
        assert (own.scope, own.sensitive, own.own, own.implies) == (
            "organization",
            True,
            False,
            (),
        )
        assert registry.permission_closure[READ] == {READ, f"{READ}{OWN_SUFFIX}"}
        assert registry.permission_closure[f"{READ}{OWN_SUFFIX}"] == {
            f"{READ}{OWN_SUFFIX}"
        }

    def test_implying_a_permission_with_an_own_variant_brings_the_variant(self) -> None:
        registry = _registry(
            _perm(READ, scope="organization", own=True),
            _perm(WRITE, scope="organization", implies=(READ,)),
        )

        assert registry.permission_closure[WRITE] == {
            WRITE,
            READ,
            f"{READ}{OWN_SUFFIX}",
        }

    def test_a_permission_may_imply_the_own_variant_of_another(self) -> None:
        registry = _registry(
            _perm(READ, scope="organization", own=True),
            _perm(
                WRITE,
                scope="organization",
                implies=(f"{READ}{OWN_SUFFIX}",),
            ),
        )

        assert registry.permission_closure[WRITE] == {WRITE, f"{READ}{OWN_SUFFIX}"}


class TestRoleMatrices:
    @pytest.fixture
    def registry(self) -> Registry:
        return build_registry(
            [
                _module(
                    "notes",
                    _perm("notes:ticket.read", default_roles=("support", "admin")),
                    _perm(
                        "notes:ticket.close",
                        implies=("notes:ticket.read",),
                        default_roles=("admin",),
                    ),
                    _perm("notes:ticket.purge"),
                    _perm(
                        READ,
                        scope="organization",
                        own=True,
                        default_roles=("admin", "member"),
                        default_roles_own=("guest",),
                    ),
                    _perm(
                        "notes:note.delete",
                        scope="organization",
                        own=True,
                        implies=(READ,),
                        default_roles=("admin",),
                        default_roles_own=("member",),
                    ),
                ),
                _module("files", _perm("files:file.read")),
            ]
        )

    def test_every_role_has_an_entry_even_without_permissions(
        self, registry: Registry
    ) -> None:
        assert set(registry.platform_role_permissions) == set(PlatformRole)
        assert set(registry.org_role_permissions) == set(OrgRole)

    def test_superadmin_holds_every_platform_permission_of_every_module(
        self, registry: Registry
    ) -> None:
        assert registry.platform_role_permissions[PlatformRole.SUPERADMIN] == {
            "notes:ticket.read",
            "notes:ticket.close",
            "notes:ticket.purge",
            "files:file.read",
        }

    def test_owner_holds_every_organization_permission_own_variants_included(
        self, registry: Registry
    ) -> None:
        assert registry.org_role_permissions[OrgRole.OWNER] == {
            READ,
            f"{READ}{OWN_SUFFIX}",
            "notes:note.delete",
            f"notes:note.delete{OWN_SUFFIX}",
        }

    def test_the_scopes_do_not_mix(self, registry: Registry) -> None:
        platform = registry.platform_role_permissions[PlatformRole.SUPERADMIN]
        organization = registry.org_role_permissions[OrgRole.OWNER]

        assert not platform & organization
        assert all(registry.permissions[name].scope == "platform" for name in platform)
        assert all(
            registry.permissions[name].scope == "organization" for name in organization
        )

    def test_a_default_role_holds_the_closure_of_what_it_is_named_for(
        self, registry: Registry
    ) -> None:
        held = registry.platform_role_permissions

        assert held[PlatformRole.ADMIN] == {"notes:ticket.read", "notes:ticket.close"}
        assert held[PlatformRole.SUPPORT] == {"notes:ticket.read"}

    def test_an_unnamed_permission_is_held_by_nobody_but_the_all_role(
        self, registry: Registry
    ) -> None:
        holders = [
            role
            for role, held in registry.platform_role_permissions.items()
            if "notes:ticket.purge" in held
        ]

        assert holders == [PlatformRole.SUPERADMIN]

    def test_default_roles_own_contributes_only_the_own_variant(
        self, registry: Registry
    ) -> None:
        held = registry.org_role_permissions

        assert held[OrgRole.GUEST] == {f"{READ}{OWN_SUFFIX}"}
        # `member`: read through default_roles, delete only as `.own`.
        assert held[OrgRole.MEMBER] == {
            READ,
            f"{READ}{OWN_SUFFIX}",
            f"notes:note.delete{OWN_SUFFIX}",
        }
        assert "notes:note.delete" not in held[OrgRole.MEMBER]

    def test_an_organization_admin_holds_what_its_permissions_imply(
        self, registry: Registry
    ) -> None:
        assert registry.org_role_permissions[OrgRole.ADMIN] == {
            READ,
            f"{READ}{OWN_SUFFIX}",
            "notes:note.delete",
            f"notes:note.delete{OWN_SUFFIX}",
        }

    def test_the_built_in_platform_roles(self) -> None:
        registry = build_registry(MODULES)
        read = "permissions:platform_role.read"
        assign = "permissions:platform_role.assign"
        held = registry.platform_role_permissions

        assert {read, assign} <= held[PlatformRole.SUPERADMIN]
        assert read in held[PlatformRole.ADMIN]
        assert read in held[PlatformRole.SUPPORT]
        assert assign not in held[PlatformRole.ADMIN] | held[PlatformRole.SUPPORT]
        assert registry.permission_closure[assign] >= {assign, read}


def _chains() -> st.SearchStrategy[list[Permission]]:
    """Organization permissions `notes:r<i>.act` implying only later ones: no cycle."""

    @st.composite
    def build(draw: st.DrawFn) -> list[Permission]:
        count = draw(st.integers(min_value=1, max_value=8))
        names = [f"notes:r{i}.act" for i in range(count)]
        permissions: list[Permission] = []
        for index, name in enumerate(names):
            later = names[index + 1 :]
            implies = (
                draw(st.lists(st.sampled_from(later), unique=True)) if later else []
            )
            permissions.append(
                _perm(
                    name,
                    scope="organization",
                    implies=tuple(implies),
                    own=draw(st.booleans()),
                )
            )
        return permissions

    return build()


def _reachable(start: str, edges: dict[str, set[str]]) -> set[str]:
    """Breadth-first reachability, the oracle for the closure."""
    seen = {start}
    queue = deque([start])
    while queue:
        for target in edges[queue.popleft()]:
            if target not in seen:
                seen.add(target)
                queue.append(target)
    return seen


@given(_chains())
def test_the_closure_contains_itself_and_is_closed_under_implication(
    permissions: list[Permission],
) -> None:
    registry = _registry(*permissions)
    closure = registry.permission_closure
    edges: dict[str, set[str]] = {}
    for permission in permissions:
        own = f"{permission.name}{OWN_SUFFIX}"
        edges[permission.name] = {
            *permission.implies,
            *([own] if permission.own else []),
        }
        if permission.own:
            edges[own] = set()

    assert set(closure) == set(registry.permissions)
    for name, held in closure.items():
        assert name in held
        assert held <= set(closure)
        assert all(closure[member] <= held for member in held)
        assert held == _reachable(name, edges)
    assert registry.org_role_permissions[OrgRole.OWNER] == set(registry.permissions)


class TestRouteCheck:
    """`check_route_permissions` reads the dependencies of the routes as mounted."""

    PLACEMENTS = ("route", "router", "included", "sub-dependency")

    @staticmethod
    def _app(placement: str, permission: str) -> FastAPI:
        guard = require_platform_permission(permission)
        app = FastAPI()
        if placement == "route":
            router = APIRouter()

            @router.get("/x", dependencies=[guard])
            async def route() -> None: ...

            app.include_router(router)
        elif placement == "router":
            router = APIRouter(dependencies=[guard])

            @router.get("/x")
            async def route() -> None: ...

            app.include_router(router)
        elif placement == "included":
            inner = APIRouter()

            @inner.get("/x", dependencies=[guard])
            async def route() -> None: ...

            outer = APIRouter(prefix="/outer")
            outer.include_router(inner, prefix="/inner")
            app.include_router(outer, prefix="/api")
        else:

            async def guarded(_: Annotated[None, guard]) -> None: ...

            @app.get("/x", dependencies=[Depends(guarded)])
            async def route() -> None: ...

        return app

    @pytest.fixture
    def registry(self) -> Registry:
        return _registry(
            _perm(READ, scope="platform"), _perm(WRITE, scope="organization")
        )

    @pytest.mark.parametrize("placement", PLACEMENTS)
    def test_a_declared_platform_permission_passes(
        self, registry: Registry, placement: str
    ) -> None:
        app = self._app(placement, READ)

        check_route_permissions(app.routes, registry)

    @pytest.mark.parametrize("placement", PLACEMENTS)
    def test_an_undeclared_permission_is_refused(
        self, registry: Registry, placement: str
    ) -> None:
        app = self._app(placement, "notes:note.missing")

        with pytest.raises(
            RegistryError, match=r"undeclared permission 'notes:note\.missing'"
        ):
            check_route_permissions(app.routes, registry)

    @pytest.mark.parametrize("placement", PLACEMENTS)
    def test_a_permission_of_the_other_scope_is_refused(
        self, registry: Registry, placement: str
    ) -> None:
        """`WRITE` is an organization permission; the dependency checks platform."""
        app = self._app(placement, WRITE)

        with pytest.raises(
            RegistryError, match=r"in scope 'platform'.*declared for 'organization'"
        ):
            check_route_permissions(app.routes, registry)

    def test_the_error_names_the_route(self, registry: Registry) -> None:
        app = self._app("included", "notes:note.missing")

        with pytest.raises(RegistryError, match=re.escape("/api/outer/inner/x")):
            check_route_permissions(app.routes, registry)

    def test_routes_without_a_permission_check_pass(self, registry: Registry) -> None:
        app = FastAPI()

        @app.get("/open")
        async def route() -> None: ...

        check_route_permissions(app.routes, registry)

    def test_create_app_refuses_a_route_with_an_undeclared_permission(
        self, monkeypatch: pytest.MonkeyPatch, settings_factory: SettingsFactory
    ) -> None:
        router = APIRouter(prefix="/notes")

        @router.get("/", dependencies=[require_platform_permission(READ)])
        async def list_notes() -> list[str]:
            return []

        monkeypatch.setattr(
            main, "MODULES", (*MODULES, _module("notes", router=router))
        )

        with pytest.raises(RegistryError, match=f"undeclared permission '{READ}'"):
            main.create_app(settings_factory())

    def test_create_app_starts_when_the_permission_is_declared(
        self, monkeypatch: pytest.MonkeyPatch, settings_factory: SettingsFactory
    ) -> None:
        router = APIRouter(prefix="/notes")

        @router.get("/", dependencies=[require_platform_permission(READ)])
        async def list_notes() -> list[str]:
            return []

        monkeypatch.setattr(
            main,
            "MODULES",
            (*MODULES, _module("notes", _perm(READ), router=router)),
        )

        assert main.create_app(settings_factory()) is not None
