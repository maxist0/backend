"""What the organizations module declares, and that its routes are guarded.

The checks at request time are tested in `tests/integration/modules/organizations/`.
"""

from fastapi.dependencies.models import Dependant
from fastapi.routing import RouteContext, iter_route_contexts

from app.core import OrgRole, RequiredPermission
from app.core.registry import build_registry
from app.modules import MODULES
from app.modules.organizations import module
from app.modules.organizations.dependencies import check_transfer, get_org_member
from app.modules.organizations.service import (
    CUSTOM_ROLES_MAX,
    GROUPS_MAX,
    INVITATION_CREATED,
    INVITATION_DAYS,
    OPEN_INVITATIONS_MAX,
    AuditEventType,
)
from tests.helpers import declared_tasks, module_tables

UPDATE = "organizations:organization.update"
MEMBER_READ = "organizations:member.read"
MEMBER_REMOVE = "organizations:member.remove"
ROLE_READ = "organizations:role.read"
ROLE_ASSIGN = "organizations:role.assign"
INVITE = "organizations:member.invite"
ROLE_MANAGE = "organizations:role.manage"
GROUP_READ = "organizations:group.read"
GROUP_MANAGE = "organizations:group.manage"
ADMIN_READ = "organizations:organization.read"
SEND_TASK = "organizations.send_invitation"
CLEANUP_TASK = "organizations.cleanup_invitations"

type Key = tuple[str, str]

LOOKUP: Key = ("POST", "/invitations/lookup")
PREVIEW: Key = ("POST", "/orgs/{org_id}/roles/{role_id}/preview")
TRANSFER: Key = ("POST", "/orgs/{org_id}/roles/{role_id}/transfer")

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
    ("GET", "/orgs/{org_id}/members/{user_id}/permissions/explain"): {ROLE_READ},
    ("GET", "/orgs/{org_id}/roles"): {ROLE_READ},
    ("POST", "/orgs/{org_id}/roles"): {ROLE_MANAGE},
    ("PATCH", "/orgs/{org_id}/roles/{role_id}"): {ROLE_MANAGE},
    ("DELETE", "/orgs/{org_id}/roles/{role_id}"): {ROLE_MANAGE},
    ("GET", "/orgs/{org_id}/roles/{role_id}/changes"): {ROLE_READ},
    PREVIEW: {ROLE_MANAGE},
    # The holder or `role.assign`: `check_transfer`, not a named permission.
    TRANSFER: set(),
    ("GET", "/orgs/{org_id}/groups"): {GROUP_READ},
    ("POST", "/orgs/{org_id}/groups"): {GROUP_MANAGE},
    ("PATCH", "/orgs/{org_id}/groups/{group_id}"): {GROUP_MANAGE},
    ("DELETE", "/orgs/{org_id}/groups/{group_id}"): {GROUP_MANAGE},
    ("GET", "/orgs/{org_id}/groups/{group_id}/members"): {GROUP_READ},
    ("POST", "/orgs/{org_id}/groups/{group_id}/members"): {GROUP_MANAGE},
    ("DELETE", "/orgs/{org_id}/groups/{group_id}/members/{user_id}"): {GROUP_MANAGE},
    ("GET", "/orgs/{org_id}/permissions/catalogue"): {ROLE_READ},
    ("GET", "/orgs/{org_id}/role-assignments"): {ROLE_READ},
    ("POST", "/orgs/{org_id}/role-assignments"): {ROLE_ASSIGN},
    ("POST", "/orgs/{org_id}/role-assignments/{assignment_id}/revoke"): {ROLE_ASSIGN},
    ("GET", "/orgs/{org_id}/invitations"): {INVITE},
    ("POST", "/orgs/{org_id}/invitations"): {INVITE},
    ("POST", "/orgs/{org_id}/invitations/{invitation_id}/revoke"): {INVITE},
    ("GET", "/invitations"): set(),
    LOOKUP: set(),
    ("POST", "/invitations/accept"): set(),
    ("POST", "/invitations/{invitation_id}/accept"): set(),
    ("POST", "/invitations/{invitation_id}/decline"): set(),
}
# The invited person's routes: they need an account, not a membership.
INVITED_PERSON_ROUTES = {key for key in GUARDS if key[1].startswith("/invitations")}
# Routes that only read or have no side effect carry no idempotency key.
NO_IDEMPOTENCY_KEY = {LOOKUP, PREVIEW}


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


def test_it_has_a_kill_switch_and_declares_its_two_tasks() -> None:
    assert module.can_disable is True
    assert sorted(t.task_name for t in declared_tasks(module.tasks)) == [
        CLEANUP_TASK,
        SEND_TASK,
    ]


def test_the_mail_task_is_subscribed_to_the_invitation_topic() -> None:
    assert INVITATION_CREATED == "organizations.invitation_created"
    assert module.topics == (INVITATION_CREATED,)
    [subscription] = module.subscriptions
    assert subscription.topic == INVITATION_CREATED
    assert subscription.task.task_name == SEND_TASK


def test_the_cleanup_runs_daily_in_utc() -> None:
    [cleanup] = [t for t in declared_tasks(module.tasks) if t.task_name == CLEANUP_TASK]

    assert cleanup.labels["schedule"] == [{"cron": "30 3 * * *"}]


def test_the_mail_task_retries_transient_errors() -> None:
    [mail] = [t for t in declared_tasks(module.tasks) if t.task_name == SEND_TASK]

    assert mail.labels["retry_on_error"] is True


def test_it_declares_its_nine_tables() -> None:
    assert module_tables(module) == {
        "organizations",
        "memberships",
        "org_roles",
        "org_role_permissions",
        "org_role_changes",
        "org_role_assignments",
        "org_groups",
        "org_group_members",
        "invitations",
    }


def test_it_declares_the_audit_events_it_writes() -> None:
    assert {event.value for event in AuditEventType} == {
        "organization_created",
        "organization_renamed",
        "member_removed",
        "member_left",
        "role_assigned",
        "role_revoked",
        "role_transferred",
        "role_created",
        "role_updated",
        "role_deleted",
        "group_created",
        "group_updated",
        "group_deleted",
        "group_member_added",
        "group_member_removed",
        "invitation_created",
        "invitation_revoked",
        "invitation_accepted",
        "invitation_declined",
    }
    assert module.audit_events is AuditEventType


def test_it_declares_nine_organization_permissions_and_one_for_the_admin() -> None:
    declared = {
        permission.name: permission
        for permission in module.permissions
        if permission.scope == "organization"
    }
    admin = [p for p in module.permissions if p.scope == "platform"]

    assert [(p.name, p.default_roles, p.sensitive) for p in admin] == [
        (ADMIN_READ, ("admin", "support"), False)
    ]
    assert set(declared) == {
        UPDATE,
        MEMBER_READ,
        MEMBER_REMOVE,
        ROLE_READ,
        ROLE_ASSIGN,
        INVITE,
        ROLE_MANAGE,
        GROUP_READ,
        GROUP_MANAGE,
    }
    assert {p.scope for p in declared.values()} == {"organization"}
    assert all(name.startswith("organizations:") for name in declared)
    assert {name for name, p in declared.items() if p.sensitive} == {
        MEMBER_REMOVE,
        ROLE_ASSIGN,
        ROLE_MANAGE,
        GROUP_MANAGE,
    }
    assert declared[MEMBER_REMOVE].implies == (MEMBER_READ,)
    assert declared[ROLE_MANAGE].implies == (ROLE_READ,)
    assert declared[GROUP_MANAGE].implies == (GROUP_READ,)
    assert declared[GROUP_READ].implies == ()
    assert declared[ROLE_ASSIGN].implies == (ROLE_READ,)
    assert declared[INVITE].implies == (MEMBER_READ, ROLE_READ)
    assert declared[UPDATE].implies == ()
    assert {name: p.default_roles for name, p in declared.items()} == {
        UPDATE: ("admin",),
        MEMBER_READ: ("admin", "member"),
        MEMBER_REMOVE: ("admin",),
        ROLE_READ: ("admin", "member"),
        ROLE_ASSIGN: ("admin",),
        INVITE: ("admin",),
        ROLE_MANAGE: ("admin",),
        GROUP_READ: ("admin", "member"),
        GROUP_MANAGE: ("admin",),
    }


def test_the_default_roles_hold_what_the_declarations_give_them() -> None:
    held = build_registry(MODULES).org_role_permissions
    everything = {
        UPDATE,
        MEMBER_READ,
        MEMBER_REMOVE,
        ROLE_READ,
        ROLE_ASSIGN,
        INVITE,
        ROLE_MANAGE,
        GROUP_READ,
        GROUP_MANAGE,
    }

    assert held[OrgRole.OWNER] == everything
    assert held[OrgRole.ADMIN] == everything
    assert held[OrgRole.MEMBER] == {MEMBER_READ, ROLE_READ, GROUP_READ}
    assert held[OrgRole.GUEST] == frozenset()


def test_it_declares_its_runtime_settings() -> None:
    declared = {setting.name: setting for setting in module.runtime_settings}

    bounds = {
        name: (setting.default, setting.minimum, setting.maximum)
        for name, setting in declared.items()
    }
    assert bounds == {
        INVITATION_DAYS: (7, 1, 30),
        OPEN_INVITATIONS_MAX: (100, 1, 10_000),
        CUSTOM_ROLES_MAX: (50, 1, 1_000),
        GROUPS_MAX: (100, 1, 10_000),
    }
    assert all(name.startswith("organizations.") for name in declared)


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


def test_the_routes_of_the_invited_person_are_not_checked_against_a_membership() -> (
    None
):
    """The invited person is no member yet: the address binds the invitation."""
    for key in INVITED_PERSON_ROUTES:
        calls = [sub.call for sub in _tree(_routes()[key].dependant)]

        assert get_org_member not in calls, key


def test_only_the_lookup_of_the_invited_person_needs_no_account() -> None:
    needing_an_account = {
        key
        for key in INVITED_PERSON_ROUTES
        if "get_current_user" in _call_names(_routes()[key])
    }

    assert INVITED_PERSON_ROUTES - needing_an_account == {LOOKUP}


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


def test_the_transfer_checks_holder_or_role_assign_before_the_idempotency_key() -> None:
    """`require_org_permission` cannot say: the holder, or a manager."""
    calls = [d.call for d in _routes()[TRANSFER].dependant.dependencies]
    names = _call_names(_routes()[TRANSFER])

    assert calls.index(check_transfer) < names.index("idempotency_guard")


def test_every_write_route_has_a_rate_limit_before_the_idempotency_key() -> None:
    for (method, path), context in _routes().items():
        if method == "GET":
            continue
        names = _call_names(context)

        assert "check_rate_limit" in names, (method, path)
        if (method, path) not in NO_IDEMPOTENCY_KEY:
            assert names.index("check_rate_limit") < names.index("idempotency_guard")


def test_only_lookup_and_preview_are_write_routes_without_an_idempotency_key() -> None:
    """They have no side effect; every other write route carries the marker."""
    without = {
        key
        for key, context in _routes().items()
        if key[0] != "GET" and "idempotency_guard" not in _call_names(context)
    }

    assert without == NO_IDEMPOTENCY_KEY


def test_only_the_reads_the_leave_and_the_founding_need_no_permission() -> None:
    open_routes = {
        key
        for key, names in GUARDS.items()
        if not names and key not in INVITED_PERSON_ROUTES and key != TRANSFER
    }

    assert open_routes == {
        ("GET", "/orgs"),
        ("POST", "/orgs"),
        ("GET", "/orgs/{org_id}"),
        ("POST", "/orgs/{org_id}/members/me/leave"),
        ("GET", "/orgs/{org_id}/members/me/permissions"),
    }


def test_the_admin_lookup_needs_the_platform_read_permission_and_a_rate_limit() -> None:
    assert module.admin is not None
    assert module.admin.router is not None
    routes = {
        (method, str(context.path)): context
        for context in iter_route_contexts(module.admin.router.routes)
        for method in context.methods or ()
    }

    assert set(routes) == {("GET", ""), ("GET", "/{org_id}")}
    for key, context in routes.items():
        required = [
            (found.name, found.scope)
            for d in context.dependant.dependencies
            if isinstance(
                found := getattr(d.call, "required_permission", None),
                RequiredPermission,
            )
        ]
        assert required == [(ADMIN_READ, "platform")], key
        assert "check_rate_limit" in _call_names(context), key
