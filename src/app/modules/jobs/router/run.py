"""`GET /runs/{run_id}`: one run record."""

import uuid

from fastapi import APIRouter, status

from app.core import DbSession, problem_responses
from app.modules.jobs import service
from app.modules.jobs.errors import JobRunNotFoundError
from app.modules.jobs.router._shared import READ_DEPENDENCIES, READ_ERRORS
from app.modules.jobs.schemas import JobRunResponse

router = APIRouter()


@router.get(
    "/runs/{run_id}",
    status_code=status.HTTP_200_OK,
    summary="Show one task run",
    dependencies=READ_DEPENDENCIES,
    responses=problem_responses(*READ_ERRORS, JobRunNotFoundError),
)
async def get_job_run(run_id: uuid.UUID, db: DbSession) -> JobRunResponse:
    """Return one run record.

    404 `job_run_not_found` if there is none (records are kept for 30
    days). Needs `jobs:job.read`.
    """
    return await service.get_run(db, run_id)
