"""The daily cleanup of published outbox rows and old inbox rows."""

import uuid
from datetime import timedelta

from sqlalchemy import delete, func, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.dml import ReturningDelete
from taskiq import TaskiqDepends

from app.core.logging import get_logger
from app.core.outbox.models import InboxEntry, OutboxMessage
from app.core.registry import OUTBOX_RETENTION_HOURS
from app.core.runtime.state import runtime_setting
from app.core.tasks import TaskDbSession, task

logger = get_logger(__name__)

CLEANUP_BATCH_SIZE = 1000
CLEANUP_MAX_BATCHES = 100


async def _delete_in_batches(
    db: AsyncSession, statement: ReturningDelete[uuid.UUID]
) -> int:
    """Run a batch-limited DELETE ... RETURNING until it deletes a short batch."""
    total = 0
    for _ in range(CLEANUP_MAX_BATCHES):
        deleted = len((await db.execute(statement)).all())
        await db.commit()
        total += deleted
        if deleted < CLEANUP_BATCH_SIZE:
            break
    return total


async def delete_old_messages(
    db: AsyncSession, retention: timedelta
) -> tuple[int, int]:
    """Delete published outbox rows and inbox rows older than `retention`.

    An inbox row must outlive every redelivery of its message (relay
    retries, task retries, the broker's reclaim); a day is far more.

    Returns:
        The deleted outbox rows and inbox rows.
    """
    old_outbox = (
        select(OutboxMessage.id)
        .where(OutboxMessage.published_at < func.now() - retention)
        .limit(CLEANUP_BATCH_SIZE)
    )
    old_inbox = (
        select(InboxEntry.consumer, InboxEntry.message_id)
        .where(InboxEntry.processed_at < func.now() - retention)
        .limit(CLEANUP_BATCH_SIZE)
    )
    outbox = await _delete_in_batches(
        db,
        delete(OutboxMessage)
        .where(OutboxMessage.id.in_(old_outbox.scalar_subquery()))
        .returning(OutboxMessage.id),
    )
    inbox = await _delete_in_batches(
        db,
        delete(InboxEntry)
        .where(tuple_(InboxEntry.consumer, InboxEntry.message_id).in_(old_inbox))
        .returning(InboxEntry.message_id),
    )
    return outbox, inbox


@task(
    task_name="maintenance.outbox_cleanup",
    retry_on_error=True,
    schedule=[{"cron": "41 4 * * *"}],
)
async def outbox_cleanup_task(db: TaskDbSession = TaskiqDepends()) -> None:
    """Delete outbox and inbox rows past `core.outbox_retention_hours`, daily.

    Idempotent: a second run finds only what the first left.

    Args:
        db: The task's database session.
    """
    outbox, inbox = await delete_old_messages(
        db, timedelta(hours=runtime_setting(OUTBOX_RETENTION_HOURS, int))
    )
    logger.info("outbox.cleanup_done", outbox_deleted=outbox, inbox_deleted=inbox)
