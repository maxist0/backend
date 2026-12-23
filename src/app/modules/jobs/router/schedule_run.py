"""`POST /schedules/{task_name}/run`: run a scheduled task now."""

from typing import Annotated

from fastapi import APIRouter, Body, Request, status

from app.core import DbSession, problem_responses
from app.modules.jobs import service
from app.modules.jobs.dependencies import TaskNamePath
from app.modules.jobs.errors import ScheduleNotFoundError
from app.modules.jobs.router._shared import WRITE_DEPENDENCIES, WRITE_ERRORS, client_ip
from app.modules.jobs.schemas import DispatchAcceptedResponse, ReasonRequest
from app.modules.users import AdminUser

router = APIRouter()


@router.post(
    "/schedules/{task_name}/run",
    status_code=status.HTTP_202_ACCEPTED,
    summary="Run a scheduled task now",
    dependencies=WRITE_DEPENDENCIES,
    responses=problem_responses(*WRITE_ERRORS, ScheduleNotFoundError),
)
async def run_schedule_now(
    task_name: TaskNamePath,
    body: Annotated[ReasonRequest, Body()],
    request: Request,
    db: DbSession,
    admin: AdminUser,
) -> DispatchAcceptedResponse:
    """Queue one run of the task now, also while it is paused.

    The relay sends it right after the answer; its run shows in the run
    records. Recorded as `jobs.schedule_run_requested` with the reason.
    Needs `jobs:job.manage` and a recent second factor.
    """
    return await service.run_schedule_now(
        db, task_name, body.reason, admin_id=admin.id, ip_address=client_ip(request)
    )
