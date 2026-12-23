"""`GET /tasks`: every task declared in this deployment."""

from fastapi import APIRouter, status

from app.core import DbSession, RegistryDep, problem_responses
from app.modules.jobs import service
from app.modules.jobs.router._shared import READ_DEPENDENCIES, READ_ERRORS
from app.modules.jobs.schemas import TaskResponse

router = APIRouter()


@router.get(
    "/tasks",
    status_code=status.HTTP_200_OK,
    summary="List the tasks",
    dependencies=READ_DEPENDENCIES,
    responses=problem_responses(*READ_ERRORS),
)
async def list_tasks(db: DbSession, registry: RegistryDep) -> list[TaskResponse]:
    """Return every task with its labels, topics, kill switch and figures.

    The figures cover the last 24 hours and the last 7 days. Not paginated:
    the list is the declared tasks, bounded by the code. Needs
    `jobs:job.read`.
    """
    return await service.list_tasks(db, registry)
