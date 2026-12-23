"""Queries of `job_dispatches` and of the runs they caused."""

import uuid
from collections.abc import Collection

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import DispatchKind, JobDispatch, JobRun, JobRunStatus

# The runs of one dispatch a page shows: its first run and the retries.
DISPATCH_RUNS_LIMIT = 100


async def get_dispatch(db: AsyncSession, dispatch_id: uuid.UUID) -> JobDispatch | None:
    """The dispatch with this id."""
    return await db.get(JobDispatch, dispatch_id)


async def runs_of_dispatch(db: AsyncSession, dispatch_id: uuid.UUID) -> list[JobRun]:
    """The runs of the message a dispatch sent, oldest first."""
    rows = await db.scalars(
        select(JobRun)
        .where(JobRun.dispatch_id == dispatch_id)
        .order_by(JobRun.started_at, JobRun.id)
        .limit(DISPATCH_RUNS_LIMIT)
    )
    return list(rows.all())


async def dispatch_labels(
    db: AsyncSession, ids: Collection[uuid.UUID]
) -> dict[uuid.UUID, tuple[DispatchKind, str, JobRunStatus | None]]:
    """Kind, task name and latest run status of each existing dispatch in `ids`."""
    if not ids:
        return {}
    latest = (
        select(JobRun.dispatch_id, JobRun.status)
        .ext(distinct_on(JobRun.dispatch_id))
        .where(JobRun.dispatch_id.in_(ids))
        .order_by(JobRun.dispatch_id, JobRun.started_at.desc())
        .subquery()
    )
    rows = await db.execute(
        select(JobDispatch.id, JobDispatch.kind, JobDispatch.task_name, latest.c.status)
        .outerjoin(latest, latest.c.dispatch_id == JobDispatch.id)
        .where(JobDispatch.id.in_(ids))
    )
    return {
        key: (kind, task_name, status) for key, kind, task_name, status in rows.all()
    }
