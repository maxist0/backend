"""`GET /messages/{task_id}`: every attempt of one task message."""

from fastapi import APIRouter, status

from app.core import DbSession, RegistryDep, problem_responses
from app.modules.jobs import service
from app.modules.jobs.errors import JobMessageNotFoundError
from app.modules.jobs.router._shared import READ_DEPENDENCIES, READ_ERRORS, TaskId
from app.modules.jobs.schemas import JobMessageResponse

router = APIRouter()


@router.get(
    "/messages/{task_id}",
    status_code=status.HTTP_200_OK,
    summary="Show every attempt of one task message",
    dependencies=READ_DEPENDENCIES,
    responses=problem_responses(*READ_ERRORS, JobMessageNotFoundError),
)
async def get_job_message(
    task_id: TaskId, db: DbSession, registry: RegistryDep
) -> JobMessageResponse:
    """Return the runs of one message and its dead letter.

    The runs are its first run and every retry, oldest first; the dead
    letter is there if it failed for good. A replay is a new message with a
    new task id. 404 `job_message_not_found` if neither a run
    nor a dead letter has the id. Needs `jobs:job.read`.
    """
    return await service.get_message(db, registry, task_id)
