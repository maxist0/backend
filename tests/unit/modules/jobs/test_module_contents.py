"""What the jobs module declares and its admin routes' guards.

The routes at request time are tested in `tests/integration/modules/jobs/`.
"""

from fastapi.routing import RouteContext, iter_route_contexts

from app.core import PlatformRole, RequiredPermission
from app.core.registry import build_registry
from app.modules import MODULES
from app.modules.jobs import module
from app.modules.jobs.router import admin_router
from app.modules.jobs.service import MANAGE, READ, AuditEventType
from app.modules.users import AdminIdempotent

WRITES = {
    ("POST", "/dead-letters/{dead_letter_id}/replay"),
    ("POST", "/dead-letters/{dead_letter_id}/discard"),
    ("POST", "/dead-letters/replay"),
    ("POST", "/schedules/{task_name}/pause"),
    ("POST", "/schedules/{task_name}/resume"),
    ("POST", "/schedules/{task_name}/run"),
    ("POST", "/admin-jobs/{name}/runs"),
}
READS = {
    ("GET", "/overview"),
    ("GET", "/runs"),
    ("GET", "/runs/{run_id}"),
    ("GET", "/messages/{task_id}"),
    ("GET", "/dispatches/{dispatch_id}"),
    ("GET", "/dead-letters"),
    ("GET", "/dead-letters/badge"),
    ("GET", "/dead-letters/{dead_letter_id}"),
    ("GET", "/schedules"),
    ("GET", "/tasks"),
    ("GET", "/admin-jobs"),
}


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


def test_the_module_is_registered_after_config_and_before_admin() -> None:
    names = [m.name for m in MODULES]

    assert names.index("config") < names.index("jobs") < names.index("admin")


def test_it_has_no_kill_switch_and_no_tables() -> None:
    """The tracking tables are core; switching the module off would hide its pages."""
    assert module.can_disable is False
    assert module.models is None
    assert module.tasks is not None
    assert "jobs.end_expired_pauses" in build_registry(MODULES).task_modules


def test_it_has_no_public_routes() -> None:
    assert list(iter_route_contexts(module.router.routes)) == []


def test_it_declares_a_read_and_a_sensitive_manage_permission() -> None:
    declared = {permission.name: permission for permission in module.permissions}

    assert (READ, MANAGE) == ("jobs:job.read", "jobs:job.manage")
    assert set(declared) == {READ, MANAGE}
    assert declared[READ].sensitive is False
    assert declared[READ].default_roles == ("admin", "support")
    assert declared[MANAGE].sensitive is True
    assert declared[MANAGE].implies == (READ,)
    assert declared[MANAGE].default_roles == ("admin",)


def test_support_reads_and_only_admins_change() -> None:
    held = build_registry(MODULES).platform_role_permissions

    assert READ in held[PlatformRole.SUPPORT]
    assert MANAGE not in held[PlatformRole.SUPPORT]
    assert MANAGE in held[PlatformRole.ADMIN]


def test_it_declares_its_audit_events_and_the_dead_letter_reference() -> None:
    registry = build_registry(MODULES)

    assert {event.event_type for event in AuditEventType} == {
        "jobs.dead_letter_replayed",
        "jobs.dead_letter_discarded",
        "jobs.schedule_paused",
        "jobs.schedule_resumed",
        "jobs.schedule_run_requested",
        "jobs.job_started",
    }
    assert {event.event_type for event in AuditEventType} <= (
        registry.audit_event_types
    )
    assert registry.entities["jobs.dead_letter"].resolve is not None
    assert registry.audit_refs[("jobs", "dead_letter_id")].kind == "jobs.dead_letter"
    assert registry.audit_refs[("jobs", "task_name")].kind == "jobs.task"
    assert registry.audit_refs[("jobs", "dispatch_id")].kind == "jobs.dispatch"
    assert registry.entities["jobs.task"].resolve is not None
    assert registry.entities["jobs.dispatch"].resolve is not None


def test_the_six_pages_need_the_read_permission_and_one_has_a_badge() -> None:
    assert module.admin is not None
    assert [
        (item.route, item.label_key, item.icon, item.permission, item.badge)
        for item in module.admin.nav
    ] == [
        ("/admin/jobs", "admin.jobs.overview", "gauge", READ, None),
        ("/admin/jobs/runs", "admin.jobs.runs", "list-checks", READ, None),
        (
            "/admin/jobs/dead-letters",
            "admin.jobs.dead_letters",
            "mail-x",
            READ,
            "/admin/jobs/dead-letters/badge",
        ),
        ("/admin/jobs/schedules", "admin.jobs.schedules", "calendar-clock", READ, None),
        ("/admin/jobs/manual", "admin.jobs.manual", "play", READ, None),
        ("/admin/jobs/tasks", "admin.jobs.tasks", "list-todo", READ, None),
    ]


def test_exactly_these_routes_exist() -> None:
    assert set(_routes()) == WRITES | READS


def test_every_read_needs_the_read_permission() -> None:
    routes = _routes()

    for key in READS:
        assert _required(routes[key]) == {READ}, key


def test_every_write_needs_manage_and_ends_with_the_idempotency_marker() -> None:
    routes = _routes()

    for key in WRITES:
        dependencies = routes[key].dependant.dependencies
        assert _required(routes[key]) == {MANAGE}, key
        assert dependencies[0].call.__name__ == "check_rate_limit", key
        marker = [d.call for d in dependencies].index(AdminIdempotent.dependency)
        assert all(
            not hasattr(d.call, "required_permission")
            and d.call.__name__ != "require_admin_job_permission"
            for d in dependencies[marker:]
        ), key


def test_a_manual_start_also_checks_the_jobs_own_permission_before_the_marker() -> None:
    calls = [
        d.call
        for d in _routes()[("POST", "/admin-jobs/{name}/runs")].dependant.dependencies
    ]

    names = [getattr(call, "__name__", "") for call in calls]
    assert names.index("require_admin_job_permission") < calls.index(
        AdminIdempotent.dependency
    )


def test_the_badge_route_comes_before_the_dead_letter_route() -> None:
    """Otherwise `/dead-letters/{dead_letter_id}` takes `badge` and answers 422."""
    paths = [str(context.path) for context in iter_route_contexts(admin_router.routes)]

    assert paths.index("/dead-letters/badge") < paths.index(
        "/dead-letters/{dead_letter_id}"
    )
