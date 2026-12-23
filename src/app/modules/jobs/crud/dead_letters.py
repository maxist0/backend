"""Queries of `dead_letters`.

Lock order: a dead letter is locked before the `job_dispatches` row of its
replay is written.
"""

import uuid
from collections.abc import Collection

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import (
    DeadLetter,
    DeadLetterReason,
    DeadLetterStatus,
    Pagination,
    paginate,
)


async def list_dead_letters(
    db: AsyncSession,
    page: Pagination,
    *,
    status: DeadLetterStatus | None,
    task_name: str | None,
    reason: DeadLetterReason | None,
) -> tuple[list[DeadLetter], str | None]:
    """One page of dead letters, newest first, with the filters that are set."""
    statement = select(DeadLetter)
    if status is not None:
        statement = statement.where(DeadLetter.status == status)
    if task_name is not None:
        statement = statement.where(DeadLetter.task_name == task_name)
    if reason is not None:
        statement = statement.where(DeadLetter.reason == reason)
    return await paginate(db, statement, key=DeadLetter.id, page=page)


async def get_dead_letter(
    db: AsyncSession, dead_letter_id: uuid.UUID, *, lock: bool = False
) -> DeadLetter | None:
    """The dead letter with this id; `lock` takes its row lock (`FOR UPDATE`)."""
    statement = select(DeadLetter).where(DeadLetter.id == dead_letter_id)
    if lock:
        statement = statement.with_for_update()
    return await db.scalar(statement)


async def dead_letter_of_message(db: AsyncSession, task_id: str) -> DeadLetter | None:
    """The latest dead letter of one task message."""
    return await db.scalar(
        select(DeadLetter)
        .where(DeadLetter.task_id == task_id)
        .order_by(DeadLetter.id.desc())
        .limit(1)
    )


async def open_count(db: AsyncSession) -> int:
    """The number of open dead letters."""
    count = await db.scalar(
        select(func.count())
        .select_from(DeadLetter)
        .where(DeadLetter.status == DeadLetterStatus.OPEN)
    )
    return int(count or 0)


async def lock_open_of_task(
    db: AsyncSession, task_name: str, *, limit: int
) -> list[DeadLetter]:
    """Lock up to `limit` open dead letters of a task, oldest first.

    `SKIP LOCKED`: a letter another request is replaying right now is left
    to it.
    """
    rows = await db.scalars(
        select(DeadLetter)
        .where(
            DeadLetter.task_name == task_name,
            DeadLetter.status == DeadLetterStatus.OPEN,
        )
        .order_by(DeadLetter.id)
        .limit(limit)
        .with_for_update(skip_locked=True)
    )
    return list(rows.all())


async def labels_of(
    db: AsyncSession, ids: Collection[uuid.UUID]
) -> dict[uuid.UUID, tuple[str, DeadLetterStatus]]:
    """The task name and status of each existing dead letter in `ids`."""
    if not ids:
        return {}
    rows = await db.execute(
        select(DeadLetter.id, DeadLetter.task_name, DeadLetter.status).where(
            DeadLetter.id.in_(ids)
        )
    )
    return {key: (task_name, status) for key, task_name, status in rows.all()}
