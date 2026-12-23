"""Queries of `job_pauses`.

Only the active pauses count: a pause past its `until` is gone for the
workers (`is_paused`) before the periodic task deletes it.
"""

import uuid
from datetime import datetime

from sqlalchemy import delete, func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import JobPause, ReasonCategory

_ACTIVE = or_(JobPause.until.is_(None), JobPause.until > func.now())


async def active_pauses(db: AsyncSession) -> dict[str, JobPause]:
    """Every active pause by task name."""
    rows = await db.scalars(select(JobPause).where(_ACTIVE))
    return {row.task_name: row for row in rows.all()}


async def active_pause(db: AsyncSession, task_name: str) -> JobPause | None:
    """The task's pause, if it is active."""
    return await db.scalar(
        select(JobPause).where(JobPause.task_name == task_name, _ACTIVE)
    )


async def put_pause(
    db: AsyncSession,
    task_name: str,
    *,
    reason_category: ReasonCategory,
    until: datetime | None,
    actor_id: uuid.UUID,
) -> None:
    """Pause the task, or replace its pause; `created_at` becomes now."""
    statement = insert(JobPause).values(
        task_name=task_name,
        reason_category=reason_category,
        until=until,
        actor_id=actor_id,
    )
    await db.execute(
        statement.on_conflict_do_update(
            index_elements=[JobPause.task_name],
            set_={
                "reason_category": statement.excluded.reason_category,
                "until": statement.excluded.until,
                "actor_id": statement.excluded.actor_id,
                "created_at": func.now(),
            },
        )
    )


async def delete_active_pause(db: AsyncSession, task_name: str) -> bool:
    """Delete the task's active pause; False if it had none."""
    deleted = await db.scalar(
        delete(JobPause)
        .where(JobPause.task_name == task_name, _ACTIVE)
        .returning(JobPause.task_name)
        .execution_options(synchronize_session=False)
    )
    return deleted is not None
