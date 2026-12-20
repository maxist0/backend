"""The audit module: registered after auth, the admin API, no tables of its own.

The audit tables are core (`app.core.audit`), so the module declares none.
"""

from fastapi.routing import iter_route_contexts

from app.core import AuditEvent, AuditEventPii, AuditSubject
from app.core.registry import build_registry
from app.modules import MODULES
from app.modules.audit import module
from app.modules.audit.service import AuditEventType

EVENT_READ = "audit:event.read"
SUBJECT_READ = "audit:subject.read"
PII_READ = "audit:pii.read"
CHAIN_VERIFY = "audit:chain.verify"


def test_the_module_is_registered_after_auth() -> None:
    names = [m.name for m in MODULES]

    assert names.index("audit") > names.index("auth")


def test_declares_no_tables_tasks_or_public_routes() -> None:
    assert module.models is None
    assert module.tasks is None
    assert module.router.routes == []


def test_it_declares_the_four_platform_permissions() -> None:
    declared = {p.name: p for p in module.permissions}

    assert {
        name: (p.scope, p.default_roles, p.sensitive, p.implies)
        for name, p in declared.items()
    } == {
        EVENT_READ: ("platform", ("admin", "support"), False, ()),
        SUBJECT_READ: ("platform", ("admin",), False, ()),
        PII_READ: ("platform", ("admin",), True, ()),
        CHAIN_VERIFY: ("platform", ("admin",), False, (EVENT_READ,)),
    }


def test_the_admin_api_routes() -> None:
    assert module.admin is not None
    assert module.admin.router is not None
    routes = {
        (method, str(context.path))
        for context in iter_route_contexts(module.admin.router.routes)
        for method in context.methods or ()
    }

    assert routes == {
        ("GET", "/events"),
        ("GET", "/events/histogram"),
        ("GET", "/events/{event_id}"),
        ("GET", "/events/{event_id}/client-data"),
        ("GET", "/event-types"),
        ("GET", "/chain"),
        ("GET", "/chain/days"),
        ("POST", "/verifications"),
    }


def test_the_histogram_route_comes_before_the_event_route() -> None:
    """`/events/{event_id}` would otherwise take `histogram` for an id (422)."""
    assert module.admin is not None
    assert module.admin.router is not None
    paths = [
        str(context.path) for context in iter_route_contexts(module.admin.router.routes)
    ]

    assert paths.index("/events/histogram") < paths.index("/events/{event_id}")


def test_contributes_read_only_views_of_the_core_audit_tables() -> None:
    assert module.admin is not None
    views = module.admin.views

    assert [view.model for view in views] == [AuditEvent, AuditSubject, AuditEventPii]
    assert all(
        not (view.can_create or view.can_edit or view.can_delete) for view in views
    )
    assert [item.route for item in module.admin.nav] == [
        "/admin/audit",
        "/admin/audit/verification",
    ]


def test_it_declares_the_client_data_read_event_and_its_reference() -> None:
    assert module.audit_events is AuditEventType
    assert {event.value for event in AuditEventType} == {"client_data_read"}
    assert AuditEventType.CLIENT_DATA_READ.event_type == "audit.client_data_read"
    assert [(ref.key, ref.kind, ref.event_module) for ref in module.audit_refs] == [
        ("event_id", "audit.event", None)
    ]
    registry = build_registry(MODULES)
    assert "audit.client_data_read" in registry.audit_event_types
    assert "audit.client_data_read" not in registry.audit_failure_types
    assert registry.audit_refs[("audit", "event_id")].kind == "audit.event"


def test_the_sealer_events_are_core_types() -> None:
    types = build_registry(MODULES).audit_event_types

    assert {"core.chain_sealed", "core.chain_verified"} <= types
