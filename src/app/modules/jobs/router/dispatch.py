"""`GET /dispatches/{dispatch_id}`: one admin replay or start and its runs."""

import uuid

from fastapi import APIRouter, status

from app.core import DbSession, problem_responses
from app.modules.jobs import service
from app.modules.jobs.errors import DispatchNotFoundError
from app.modules.jobs.router._shared import READ_DEPENDENCIES, READ_ERRORS
from app.modules.jobs.schemas import DispatchResponse

router = APIRouter()


@router.get(
    "/dispatches/{dispatch_id}",
    status_code=status.HTTP_200_OK,
    summary="Show one replay or manual start",
    dependencies=READ_DEPENDENCIES,
    responses=problem_responses(*READ_ERRORS, DispatchNotFoundError),
)
async def get_job_dispatch(dispatch_id: uuid.UUID, db: DbSession) -> DispatchResponse:
    """Return a replay, "run now" or manual start and the runs of its message.

    The runs are oldest first (its first run and every retry); the list is
    empty until a worker ran it. The arguments are never shown. 404
    `dispatch_not_found` if there is none (kept for 30 days after it was
    sent). Needs `jobs:job.read`.
    """
    return await service.get_dispatch(db, dispatch_id)
