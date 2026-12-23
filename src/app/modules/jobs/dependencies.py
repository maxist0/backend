"""FastAPI dependencies of the jobs admin routes."""

from typing import Annotated

from fastapi import Path

from app.core import (
    DbSession,
    PermissionDeniedError,
    RegistryDep,
    count_denied,
    platform_permissions,
)
from app.modules.jobs import service
from app.modules.jobs.schemas import TASK_NAME_MAX_LENGTH
from app.modules.users import AdminUser

TaskNamePath = Annotated[
    str, Path(min_length=1, max_length=TASK_NAME_MAX_LENGTH, description="A task name.")
]


async def require_admin_job_permission(
    name: TaskNamePath, admin: AdminUser, db: DbSession, registry: RegistryDep
) -> None:
    """Route dependency: the admin holds the permission of the named admin job.

    In addition to `jobs:job.manage`; listed before `AdminIdempotent`, so a
    replay is checked too. Read from PostgreSQL on every request.

    Raises:
        AdminJobNotFoundError: No module declares a job of this name.
        PermissionDeniedError: The admin does not hold its permission.
    """
    job = service.find_admin_job(registry, name)
    if job.permission not in await platform_permissions(db, admin.id, registry):
        count_denied(job.permission)
        raise PermissionDeniedError
