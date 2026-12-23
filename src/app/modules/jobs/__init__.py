"""The jobs module: the admin plane of the background work.

The tracking is core (`app.core.jobs`): the worker records every run and
dead letter, the relay sends the admin's dispatches, every process holds
the pauses. This module adds the admin API and its six pages: overview,
runs, dead letters (replay, discard), schedules (pause, resume, run now),
manual starts and the task catalogue. `support` reads; every change needs
`jobs:job.manage`, a recent second factor and a reason, and is audited.
See ADR 0035.
"""

from app.core import (
    AdminContribution,
    AdminNavItem,
    AuditRef,
    EntityKind,
    Module,
    Permission,
)
from app.modules.jobs import service, tasks
from app.modules.jobs.router import admin_router, router
from app.modules.jobs.service import MANAGE, READ

_DEAD_LETTER = "jobs.dead_letter"
_TASK = "jobs.task"
_DISPATCH = "jobs.dispatch"

# No kill switch: its routes are admin routes, which stay reachable while a
# module is switched off, and the tracking is core; switching it off would
# only stop the end of expired pauses and hide its pages from the manifest.
module = Module(
    name="jobs",
    router=router,
    tasks=tasks,
    can_disable=False,
    permissions=(
        Permission(
            name=READ,
            scope="platform",
            description="See the background work: runs, dead letters, schedules "
            "and tasks",
            default_roles=("admin", "support"),
        ),
        Permission(
            name=MANAGE,
            scope="platform",
            description="Replay and discard dead letters, pause, resume and start "
            "tasks",
            implies=(READ,),
            sensitive=True,
            default_roles=("admin",),
        ),
    ),
    audit_events=service.AuditEventType,
    entities=(
        EntityKind(
            name=_DEAD_LETTER, read_permission=READ, resolve=service.dead_letter_labels
        ),
        EntityKind(
            name=_TASK, read_permission=READ, resolve=service.task_entity_labels
        ),
        EntityKind(
            name=_DISPATCH, read_permission=READ, resolve=service.dispatch_labels
        ),
    ),
    audit_refs=(
        AuditRef(key="dead_letter_id", kind=_DEAD_LETTER),
        AuditRef(key="task_name", kind=_TASK),
        AuditRef(key="dispatch_id", kind=_DISPATCH),
    ),
    admin=AdminContribution(
        router=admin_router,
        nav=(
            AdminNavItem(
                label_key="admin.jobs.overview",
                route="/admin/jobs",
                icon="gauge",
                permission=READ,
            ),
            AdminNavItem(
                label_key="admin.jobs.runs",
                route="/admin/jobs/runs",
                icon="list-checks",
                permission=READ,
            ),
            AdminNavItem(
                label_key="admin.jobs.dead_letters",
                route="/admin/jobs/dead-letters",
                icon="mail-x",
                permission=READ,
                badge="/admin/jobs/dead-letters/badge",
            ),
            AdminNavItem(
                label_key="admin.jobs.schedules",
                route="/admin/jobs/schedules",
                icon="calendar-clock",
                permission=READ,
            ),
            AdminNavItem(
                label_key="admin.jobs.manual",
                route="/admin/jobs/manual",
                icon="play",
                permission=READ,
            ),
            AdminNavItem(
                label_key="admin.jobs.tasks",
                route="/admin/jobs/tasks",
                icon="list-todo",
                permission=READ,
            ),
        ),
    ),
)

__all__ = ["module"]
