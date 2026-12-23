"""Run records: the list, one run, and every attempt of one message."""

import uuid
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from app.core import JobRunStatus, Page, Pagination, Registry
from app.modules.jobs import crud
from app.modules.jobs.errors import JobMessageNotFoundError, JobRunNotFoundError
from app.modules.jobs.schemas import JobMessageResponse, JobRunResponse
from app.modules.jobs.service._shared import dead_letter_response, run_response


async def list_runs(
    db: AsyncSession,
    page: Pagination,
    *,
    task_name: str | None,
    status: JobRunStatus | None,
    started_from: datetime | None,
    started_to: datetime | None,
) -> Page[JobRunResponse]:
    """One page of run records, newest first.

    Args:
        db: The request's session.
        page: The route's pagination.
        task_name: Only this task's runs.
        status: Only runs that ended so.
        started_from: Started at or after.
        started_to: Started before.

    Returns:
        The page.
    """
    rows, next_cursor = await crud.list_runs(
        db,
        page,
        task_name=task_name,
        status=status,
        started_from=started_from,
        started_to=started_to,
    )
    return Page(items=[run_response(row) for row in rows], next_cursor=next_cursor)


async def get_run(db: AsyncSession, run_id: uuid.UUID) -> JobRunResponse:
    """One run record.

    Raises:
        JobRunNotFoundError: No run has this id.
    """
    row = await crud.get_run(db, run_id)
    if row is None:
        raise JobRunNotFoundError
    return run_response(row)


async def get_message(
    db: AsyncSession, registry: Registry, task_id: str
) -> JobMessageResponse:
    """Every attempt of one task message, and its dead letter if it has one.

    Raises:
        JobMessageNotFoundError: Neither a run nor a dead letter has the id.
    """
    runs = await crud.runs_of_message(db, task_id)
    dead_letter = await crud.dead_letter_of_message(db, task_id)
    if not runs and dead_letter is None:
        raise JobMessageNotFoundError
    return JobMessageResponse(
        task_id=task_id,
        runs=[run_response(row) for row in runs],
        dead_letter=None
        if dead_letter is None
        else dead_letter_response(registry, dead_letter),
    )
