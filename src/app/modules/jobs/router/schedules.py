"""`GET /schedules`: every task that runs on a cron schedule."""

from fastapi import APIRouter, status

from app.core import DbSession, RegistryDep, problem_responses
from app.modules.jobs import service
from app.modules.jobs.router._shared import READ_DEPENDENCIES, READ_ERRORS
from app.modules.jobs.schemas import ScheduleResponse

router = APIRouter()


@router.get(
    "/schedules",
    status_code=status.HTTP_200_OK,
    summary="List the scheduled tasks",
    dependencies=READ_DEPENDENCIES,
    responses=problem_responses(*READ_ERRORS),
)
async def list_schedules(
    db: DbSession, registry: RegistryDep
) -> list[ScheduleResponse]:
    """Return every scheduled task with its next three runs, last run and pause.

    Not paginated: the list is the modules' declarations, bounded by the
    code. Times are UTC. Needs `jobs:job.read`.
    """
    return await service.list_schedules(db, registry)
