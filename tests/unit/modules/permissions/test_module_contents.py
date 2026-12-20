"""What the permissions module declares, and that its admin routes are guarded.

The checks at request time are tested in `tests/integration/modules/permissions/`.
"""

from fastapi.routing import RouteContext, iter_route_contexts

from app.core import PlatformRole, RequiredPermission
from app.core.registry import build_registry
from app.modules import MODULES
from app.modules.permissions import ASSIGN, READ, module
from app.modules.permissions.router import admin_router


def _routes() -> dict[tuple[str, str], RouteContext]:
    return {
        (method, str(context.path)): context
        for context in iter_route_contexts(admin_router.routes)
        for method in context.methods or ()
    }


def _required(context: RouteContext) -> set[str]:
    return {
        required.name
        for dependency in context.dependant.dependencies
        if isinstance(
            required := getattr(dependency.call, "required_permission", None),
            RequiredPermission,
        )
    }


def test_the_module_is_registered_after_auth_and_before_audit() -> None:
    names = [m.name for m in MODULES]

    assert names.index("auth") < names.index("permissions") < names.index("audit")


def test_it_has_no_kill_switch_tables_or_tasks() -> None:
    """The assignment table is core; switching the module off must not hide it."""
    assert module.can_disable is False
    assert module.models is None
    assert module.tasks is None
    assert module.router.routes == []


def test_it_declares_a_read_and_a_sensitive_assign_permission() -> None:
    declared = {permission.name: permission for permission in module.permissions}

    assert set(declared) == {READ, ASSIGN}
    assert all(permission.scope == "platform" for permission in declared.values())
    assert declared[READ].sensitive is False
    assert declared[READ].default_roles == ("admin", "support")
    assert declared[ASSIGN].sensitive is True
    assert declared[ASSIGN].implies == (READ,)
    assert declared[ASSIGN].default_roles == ()


def test_the_sidebar_entry_needs_a_declared_permission() -> None:
    assert module.admin is not None
    assert [item.permission for item in module.admin.nav] == [READ]


def test_the_view_of_the_assignments_is_read_only() -> None:
    assert module.admin is not None
    [view] = module.admin.views

    assert (view.can_create, view.can_edit, view.can_delete) == (False, False, False)


def test_every_admin_route_but_me_names_the_permission_it_needs() -> None:
    """Deny by default: a route added without a check shows up here."""
    needed = {key: _required(context) for key, context in _routes().items()}

    assert needed == {
        ("GET", "/me"): set(),
        ("GET", "/catalogue"): {READ},
        ("GET", "/assignments"): {READ},
        ("GET", "/assignments/{assignment_id}"): {READ},
        ("POST", "/assignments"): {ASSIGN},
        ("POST", "/assignments/{assignment_id}/revoke"): {ASSIGN},
    }


def test_the_permission_is_checked_before_the_idempotency_key() -> None:
    """A replay skips what follows the marker, so the check must come first."""
    for key in [
        ("POST", "/assignments"),
        ("POST", "/assignments/{assignment_id}/revoke"),
    ]:
        calls = [d.call for d in _routes()[key].dependant.dependencies]
        names = [getattr(call, "__name__", "") for call in calls]
        checked = next(
            i for i, call in enumerate(calls) if hasattr(call, "required_permission")
        )

        assert checked < names.index("idempotency_guard"), key


def test_only_the_superadmin_role_gets_to_assign_by_default() -> None:
    held = build_registry(MODULES).platform_role_permissions

    assert [role for role in PlatformRole if ASSIGN in held[role]] == [
        PlatformRole.SUPERADMIN
    ]
