"""`POST /schedules/{task_name}/resume`: end a scheduled task's pause."""

from typing import Annotated

from fastapi import APIRouter, Body, Request, status

from app.core import DbSession, RegistryDep, problem_responses
from app.modules.jobs import service
from app.modules.jobs.dependencies import TaskNamePath
from app.modules.jobs.errors import ScheduleNotFoundError, ScheduleNotPausedError
from app.modules.jobs.router._shared import WRITE_DEPENDENCIES, WRITE_ERRORS, client_ip
from app.modules.jobs.schemas import ReasonRequest, ScheduleResponse
from app.modules.users import AdminUser

router = APIRouter()


@router.post(
    "/schedules/{task_name}/resume",
    status_code=status.HTTP_200_OK,
    summary="Resume a scheduled task",
    dependencies=WRITE_DEPENDENCIES,
    responses=problem_responses(
        *WRITE_ERRORS, ScheduleNotFoundError, ScheduleNotPausedError
    ),
)
async def resume_schedule(
    task_name: TaskNamePath,
    body: Annotated[ReasonRequest, Body()],
    request: Request,
    db: DbSession,
    registry: RegistryDep,
    admin: AdminUser,
) -> ScheduleResponse:
    """End the task's pause now in every worker.

    Recorded as `jobs.schedule_resumed` with the reason. 409
    `schedule_not_paused` if it is not paused. Needs `jobs:job.manage` and a
    recent second factor.
    """
    return await service.resume_schedule(
        db,
        registry,
        task_name,
        body.reason,
        admin_id=admin.id,
        ip_address=client_ip(request),
    )
