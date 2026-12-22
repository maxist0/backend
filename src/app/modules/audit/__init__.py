"""The audit module: the admin search and the chain status of the audit trail.

The trail itself (tables, writer, sealer, retention) is core
(`app.core.audit`), because every module writes to it. This module adds what
people look at: the search API, the chain status and verification, and the
sqladmin views. References to other modules' objects are labelled through
the registry's entity kinds (ADR 0034). See documentation/audit.md.
"""

from app.core import (
    AdminContribution,
    AdminNavItem,
    AuditRef,
    EntityKind,
    Module,
    Permission,
)
from app.modules.audit import service
from app.modules.audit.admin import VIEWS
from app.modules.audit.router import admin_router, router

# No kill switch: its routes are admin routes, which stay reachable while a
# module is switched off, and the trail itself is core (`record_audit`), so
# switching the module off would change nothing.
module = Module(
    name="audit",
    router=router,
    can_disable=False,
    permissions=(
        Permission(
            name=service.EVENT_READ,
            scope="platform",
            description="Search the audit trail and see the chain status",
            default_roles=("admin", "support"),
        ),
        Permission(
            name=service.SUBJECT_READ,
            scope="platform",
            description="See which user an audit pseudonym names, and search by user",
            default_roles=("admin",),
        ),
        Permission(
            name=service.PII_READ,
            scope="platform",
            description="See the IP address and user agent of audit events",
            sensitive=True,
            default_roles=("admin",),
        ),
        Permission(
            name=service.CHAIN_VERIFY,
            scope="platform",
            description="Verify the audit chain on demand",
            implies=(service.EVENT_READ,),
            default_roles=("admin",),
        ),
    ),
    audit_events=service.AuditEventType,
    entities=(EntityKind(name="audit.event", read_permission=service.EVENT_READ),),
    audit_refs=(AuditRef(key="event_id", kind="audit.event"),),
    admin=AdminContribution(
        router=admin_router,
        nav=(
            AdminNavItem(
                label_key="admin.audit.events",
                route="/admin/audit",
                icon="workflow",
                permission=service.EVENT_READ,
            ),
            AdminNavItem(
                label_key="admin.audit.verification",
                route="/admin/audit/verification",
                icon="shield-check",
                permission=service.EVENT_READ,
            ),
        ),
        views=VIEWS,
    ),
)

__all__ = ["module"]
