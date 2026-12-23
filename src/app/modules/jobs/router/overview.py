"""`GET /overview`: the state of the background work at a glance."""

from fastapi import APIRouter, status

from app.core import DbSession, StateRedis, problem_responses
from app.modules.jobs import service
from app.modules.jobs.router._shared import READ_DEPENDENCIES, READ_ERRORS
from app.modules.jobs.schemas import JobsOverviewResponse

router = APIRouter()


@router.get(
    "/overview",
    status_code=status.HTTP_200_OK,
    summary="Show the state of the background work",
    dependencies=READ_DEPENDENCIES,
    responses=problem_responses(*READ_ERRORS),
)
async def get_jobs_overview(db: DbSession, client: StateRedis) -> JobsOverviewResponse:
    """Return the queue, the outbox, the dead letters, the workers and the scheduler.

    Also the open dead letters and the runs of the last 24 hours per hour.
    While the broker's Redis is unreachable, `state_available` is false and
    `queue`, `workers` and `scheduler` are null; the rest still shows.
    Needs `jobs:job.read`.
    """
    return await service.jobs_overview(db, client)
