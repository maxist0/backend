"""`GET /runs`: the run records, newest first."""

from typing import Annotated

from fastapi import APIRouter, Query, status
from fastapi.exceptions import RequestValidationError
from pydantic import AwareDatetime

from app.core import DbSession, JobRunStatus, Page, Pagination, problem_responses
from app.modules.jobs import service
from app.modules.jobs.router._shared import READ_DEPENDENCIES, READ_ERRORS
from app.modules.jobs.schemas import TASK_NAME_MAX_LENGTH, JobRunResponse

router = APIRouter()


@router.get(
    "/runs",
    status_code=status.HTTP_200_OK,
    summary="List the task runs",
    dependencies=READ_DEPENDENCIES,
    responses=problem_responses(*READ_ERRORS),
)
async def list_job_runs(
    db: DbSession,
    page: Pagination,
    task_name: Annotated[
        str | None, Query(min_length=1, max_length=TASK_NAME_MAX_LENGTH)
    ] = None,
    run_status: Annotated[
        JobRunStatus | None, Query(alias="status", description="How the run ended.")
    ] = None,
    started_from: Annotated[
        AwareDatetime | None,
        Query(
            alias="from", description="Started at or after; RFC 3339 with an offset."
        ),
    ] = None,
    started_to: Annotated[
        AwareDatetime | None,
        Query(alias="to", description="Started before; RFC 3339 with an offset."),
    ] = None,
) -> Page[JobRunResponse]:
    """Return one page of run records, newest first, kept for 30 days.

    A record holds the outcome, attempt, duration, worker, request id and
    the counts the task returned; never its arguments or error message.
    `from` must be before `to`. Needs `jobs:job.read`.
    """
    if (
        started_from is not None
        and started_to is not None
        and started_from >= started_to
    ):
        raise RequestValidationError(
            [
                {
                    "type": "value_error",
                    "loc": ("query", "to"),
                    "msg": "Must be after from",
                }
            ]
        )
    return await service.list_runs(
        db,
        page,
        task_name=task_name,
        status=run_status,
        started_from=started_from,
        started_to=started_to,
    )
