"""The audit module is registered after auth and only contributes admin views.

The audit tables are core (`app.core.audit`), so the module declares none.
"""

from app.core import AuditEvent, AuditEventPii, AuditSubject
from app.modules import MODULES
from app.modules.audit import module


def test_the_module_is_registered_after_auth() -> None:
    names = [m.name for m in MODULES]

    assert names.index("audit") > names.index("auth")


def test_declares_no_tables_tasks_or_routes() -> None:
    assert module.models is None
    assert module.tasks is None
    assert module.router.routes == []


def test_contributes_read_only_views_of_the_core_audit_tables() -> None:
    assert module.admin is not None
    views = module.admin.views

    assert [view.model for view in views] == [AuditEvent, AuditSubject, AuditEventPii]
    assert all(
        not (view.can_create or view.can_edit or view.can_delete) for view in views
    )
