"""`POST /schedules/{task_name}/pause`: skip a scheduled task's runs."""

from typing import Annotated

from fastapi import APIRouter, Body, Request, status

from app.core import DbSession, RegistryDep, problem_responses
from app.modules.jobs import service
from app.modules.jobs.dependencies import TaskNamePath
from app.modules.jobs.errors import ScheduleNotFoundError, ScheduleNotPausableError
from app.modules.jobs.router._shared import WRITE_DEPENDENCIES, WRITE_ERRORS, client_ip
from app.modules.jobs.schemas import PauseScheduleRequest, ScheduleResponse
from app.modules.users import AdminUser

router = APIRouter()


@router.post(
    "/schedules/{task_name}/pause",
    status_code=status.HTTP_200_OK,
    summary="Pause a scheduled task",
    dependencies=WRITE_DEPENDENCIES,
    responses=problem_responses(
        *WRITE_ERRORS, ScheduleNotFoundError, ScheduleNotPausableError
    ),
)
async def pause_schedule(
    task_name: TaskNamePath,
    body: Annotated[PauseScheduleRequest, Body()],
    request: Request,
    db: DbSession,
    registry: RegistryDep,
    admin: AdminUser,
) -> ScheduleResponse:
    """Skip the task's runs in every worker until resumed or until `until`.

    A paused task's runs are recorded as `skipped_paused`; "run now" still
    runs it. Pausing a paused task replaces its pause. Recorded as
    `jobs.schedule_paused` with the reason. 409 `schedule_not_pausable` for
    the task that ends expired pauses (`pausable: false`). Needs `jobs:job.manage` and a
    recent second factor.
    """
    return await service.pause_schedule(
        db, registry, task_name, body, admin_id=admin.id, ip_address=client_ip(request)
    )
