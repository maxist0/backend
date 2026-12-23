"""`POST /dead-letters/replay`: replay the open dead letters of one task."""

from typing import Annotated

from fastapi import APIRouter, Body, Request, status

from app.core import DbSession, problem_responses
from app.modules.jobs import service
from app.modules.jobs.errors import TaskNotFoundError
from app.modules.jobs.router._shared import WRITE_DEPENDENCIES, WRITE_ERRORS, client_ip
from app.modules.jobs.schemas import BulkReplayRequest, BulkReplayResponse
from app.modules.users import AdminUser

router = APIRouter()


@router.post(
    "/dead-letters/replay",
    status_code=status.HTTP_200_OK,
    summary="Replay the open dead letters of one task",
    dependencies=WRITE_DEPENDENCIES,
    responses=problem_responses(*WRITE_ERRORS, TaskNotFoundError),
)
async def replay_dead_letters(
    body: Annotated[BulkReplayRequest, Body()],
    request: Request,
    db: DbSession,
    admin: AdminUser,
) -> BulkReplayResponse:
    """Send the oldest open dead letters of the task again, at most 100 per call.

    Each is recorded as `jobs.dead_letter_replayed` with the reason. Call
    again while `replayed` is 100. 404 `task_not_found` for a task that is
    not declared. Needs `jobs:job.manage` and a recent second factor.
    """
    return await service.replay_dead_letters_of_task(
        db,
        body.task_name,
        body.reason,
        admin_id=admin.id,
        ip_address=client_ip(request),
    )
