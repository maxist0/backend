"""What the organizations module declares, and that its routes are guarded.

The checks at request time are tested in `tests/integration/modules/organizations/`.
"""

from fastapi.dependencies.models import Dependant
from fastapi.routing import RouteContext, iter_route_contexts

from app.core import OrgRole, RequiredPermission
from app.core.registry import build_registry
from app.modules import MODULES
from app.modules.organizations import module
from app.modules.organizations.dependencies import get_org_member
from app.modules.organizations.service import AuditEventType
from tests.helpers import module_tables

UPDATE = "organizations:organization.update"
MEMBER_READ = "organizations:member.read"
MEMBER_REMOVE = "organizations:member.remove"
ROLE_READ = "organizations:role.read"
ROLE_ASSIGN = "organizations:role.assign"

type Key = tuple[str, str]

# Method and path -> the organization permissions the route checks.
GUARDS: dict[Key, set[str]] = {
    ("GET", "/orgs"): set(),
    ("POST", "/orgs"): set(),
    ("GET", "/orgs/{org_id}"): set(),
    ("PATCH", "/orgs/{org_id}"): {UPDATE},
    ("GET", "/orgs/{org_id}/members"): {MEMBER_READ},
    ("DELETE", "/orgs/{org_id}/members/{user_id}"): {MEMBER_REMOVE},
    ("POST", "/orgs/{org_id}/members/me/leave"): set(),
    ("GET", "/orgs/{org_id}/members/me/permissions"): set(),
    ("GET", "/orgs/{org_id}/roles"): {ROLE_READ},
    ("GET", "/orgs/{org_id}/permissions/catalogue"): {ROLE_READ},
    ("GET", "/orgs/{org_id}/role-assignments"): {ROLE_READ},
    ("POST", "/orgs/{org_id}/role-assignments"): {ROLE_ASSIGN},
    ("POST", "/orgs/{org_id}/role-assignments/{assignment_id}/revoke"): {ROLE_ASSIGN},
}


def _routes() -> dict[Key, RouteContext]:
    return {
        (method, str(context.path)): context
        for context in iter_route_contexts(module.router.routes)
        for method in context.methods or ()
    }


def _tree(dependant: Dependant) -> list[Dependant]:
    found: list[Dependant] = []
    for sub in dependant.dependencies:
        found.append(sub)
        found += _tree(sub)
    return found


def _required(context: RouteContext) -> set[str]:
    scopes = set()
    names = set()
    for sub in _tree(context.dependant):
        required = getattr(sub.call, "required_permission", None)
        if isinstance(required, RequiredPermission):
            names.add(required.name)
            scopes.add(required.scope)
    assert scopes <= {"organization"}
    return names


def _call_names(context: RouteContext) -> list[str]:
    return [getattr(d.call, "__name__", "") for d in context.dependant.dependencies]


def test_the_module_is_registered_after_permissions_and_before_audit() -> None:
    names = [m.name for m in MODULES]

    assert (
        names.index("permissions") < names.index("organizations") < names.index("audit")
    )


def test_it_has_a_kill_switch_and_no_tasks() -> None:
    assert module.can_disable is True
    assert module.tasks is None


def test_it_declares_its_four_tables() -> None:
    assert module_tables(module) == {
        "organizations",
        "memberships",
        "org_roles",
        "org_role_assignments",
    }


def test_it_declares_the_audit_events_it_writes() -> None:
    assert {event.value for event in AuditEventType} == {
        "organization_created",
        "organization_renamed",
        "member_removed",
        "member_left",
        "role_assigned",
        "role_revoked",
    }
    assert module.audit_events is AuditEventType


def test_it_declares_five_organization_permissions() -> None:
    declared = {permission.name: permission for permission in module.permissions}

    assert set(declared) == {UPDATE, MEMBER_READ, MEMBER_REMOVE, ROLE_READ, ROLE_ASSIGN}
    assert {p.scope for p in declared.values()} == {"organization"}
    assert all(name.startswith("organizations:") for name in declared)
    assert {name for name, p in declared.items() if p.sensitive} == {
        MEMBER_REMOVE,
        ROLE_ASSIGN,
    }
    assert declared[MEMBER_REMOVE].implies == (MEMBER_READ,)
    assert declared[ROLE_ASSIGN].implies == (ROLE_READ,)
    assert declared[UPDATE].implies == ()
    assert {name: p.default_roles for name, p in declared.items()} == {
        UPDATE: ("admin",),
        MEMBER_READ: ("admin", "member"),
        MEMBER_REMOVE: ("admin",),
        ROLE_READ: ("admin", "member"),
        ROLE_ASSIGN: ("admin",),
    }


def test_the_default_roles_hold_what_the_declarations_give_them() -> None:
    held = build_registry(MODULES).org_role_permissions
    everything = {UPDATE, MEMBER_READ, MEMBER_REMOVE, ROLE_READ, ROLE_ASSIGN}

    assert held[OrgRole.OWNER] == everything
    assert held[OrgRole.ADMIN] == everything
    assert held[OrgRole.MEMBER] == {MEMBER_READ, ROLE_READ}
    assert held[OrgRole.GUEST] == frozenset()


def test_the_router_has_exactly_the_documented_routes() -> None:
    assert set(_routes()) == set(GUARDS)


def test_every_route_names_the_permission_it_needs() -> None:
    """Deny by default: a route added without a check shows up here."""
    needed = {key: _required(context) for key, context in _routes().items()}

    assert needed == GUARDS


def test_every_route_of_an_organization_checks_the_membership() -> None:
    """The membership check is `get_org_member`, through the guard or the context."""
    for (method, path), context in _routes().items():
        if "{org_id}" not in path:
            continue
        calls = [sub.call for sub in _tree(context.dependant)]

        assert get_org_member in calls, (method, path)


def test_the_permission_is_checked_before_the_idempotency_key() -> None:
    """A replay skips what follows the marker, so every check must come first."""
    for key, context in _routes().items():
        names = _call_names(context)
        if "idempotency_guard" not in names:
            continue
        if GUARDS[key]:
            guard = next(
                i
                for i, d in enumerate(context.dependant.dependencies)
                if hasattr(d.call, "required_permission")
            )
            assert guard < names.index("idempotency_guard"), key


def test_every_write_route_has_a_rate_limit_before_the_idempotency_key() -> None:
    for (method, path), context in _routes().items():
        if method == "GET":
            continue
        names = _call_names(context)

        assert "check_rate_limit" in names, (method, path)
        assert names.index("check_rate_limit") < names.index("idempotency_guard")


def test_only_the_reads_the_leave_and_the_founding_need_no_permission() -> None:
    open_routes = {key for key, names in GUARDS.items() if not names}

    assert open_routes == {
        ("GET", "/orgs"),
        ("POST", "/orgs"),
        ("GET", "/orgs/{org_id}"),
        ("POST", "/orgs/{org_id}/members/me/leave"),
        ("GET", "/orgs/{org_id}/members/me/permissions"),
    }
