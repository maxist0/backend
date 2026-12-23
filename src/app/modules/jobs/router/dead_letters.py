"""`GET /dead-letters`: the dead letters, newest first."""

from typing import Annotated

from fastapi import APIRouter, Query, status

from app.core import (
    DbSession,
    DeadLetterReason,
    DeadLetterStatus,
    Page,
    Pagination,
    RegistryDep,
    problem_responses,
)
from app.modules.jobs import service
from app.modules.jobs.router._shared import READ_DEPENDENCIES, READ_ERRORS
from app.modules.jobs.schemas import TASK_NAME_MAX_LENGTH, DeadLetterResponse

router = APIRouter()


@router.get(
    "/dead-letters",
    status_code=status.HTTP_200_OK,
    summary="List the dead letters",
    dependencies=READ_DEPENDENCIES,
    responses=problem_responses(*READ_ERRORS),
)
async def list_dead_letters(
    db: DbSession,
    registry: RegistryDep,
    page: Pagination,
    letter_status: Annotated[DeadLetterStatus | None, Query(alias="status")] = None,
    task_name: Annotated[
        str | None, Query(min_length=1, max_length=TASK_NAME_MAX_LENGTH)
    ] = None,
    reason: Annotated[DeadLetterReason | None, Query()] = None,
) -> Page[DeadLetterResponse]:
    """Return one page of dead letters, newest first, kept for 90 days.

    A dead letter is a task message that failed for good: its last retry
    failed, it ran past its timeout, it was delivered too often or it
    expired before it ran. Needs `jobs:job.read`.
    """
    return await service.list_dead_letters(
        db, registry, page, status=letter_status, task_name=task_name, reason=reason
    )
