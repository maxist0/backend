"""The hourly cleanup of expired idempotency keys."""

from datetime import timedelta

from prometheus_client import Counter
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from taskiq import TaskiqDepends

from app.core.idempotency.models import IdempotencyKey
from app.core.logging import get_logger
from app.core.registry import IDEMPOTENCY_RETENTION_HOURS
from app.core.runtime.state import runtime_setting
from app.core.tasks import TaskDbSession, task

logger = get_logger(__name__)

CLEANUP_BATCH_SIZE = 1000
CLEANUP_MAX_BATCHES = 100

# Counted in the worker. A capped run leaves rows for the next hour; runs that
# keep hitting the cap mean keys arrive faster than the cleanup deletes them.
CLEANUP_CAPPED = Counter(
    "idempotency_cleanup_capped_total",
    "Cleanup runs that stopped at the batch cap with expired keys left.",
)


async def delete_expired_keys(
    db: AsyncSession,
    retention: timedelta,
    *,
    batch_size: int,
    max_batches: int,
    dry_run: bool = False,
) -> tuple[int, bool]:
    """Delete keys older than `retention`, one transaction per batch.

    Rows locked by a request storing its response are skipped (`SKIP
    LOCKED`) and go in the next run. A dry run deletes in one transaction
    and rolls it back, so it only counts.

    Returns:
        The number of deleted rows, and whether the run hit `max_batches`.
    """
    total = 0
    capped = False
    for _ in range(max_batches):
        batch = (
            select(IdempotencyKey.id)
            .where(IdempotencyKey.created_at < func.now() - retention)
            .order_by(IdempotencyKey.created_at)
            .limit(batch_size)
            .with_for_update(skip_locked=True)
        )
        result = await db.execute(
            delete(IdempotencyKey)
            .where(IdempotencyKey.id.in_(batch.scalar_subquery()))
            .returning(IdempotencyKey.id)
            .execution_options(synchronize_session=False)
        )
        deleted = len(result.all())
        if not dry_run:
            await db.commit()
        total += deleted
        if deleted < batch_size:
            break
    else:
        capped = True
    if dry_run:
        await db.rollback()
    return total, capped


@task(
    task_name="maintenance.idempotency_cleanup",
    retry_on_error=True,
    schedule=[{"cron": "23 * * * *"}],
)
async def idempotency_cleanup_task(
    *, dry_run: bool = False, db: TaskDbSession = TaskiqDepends()
) -> dict[str, int]:
    """Delete idempotency keys past `core.idempotency_retention_hours`, hourly.

    At most `CLEANUP_MAX_BATCHES` batches of `CLEANUP_BATCH_SIZE` rows per
    run; a capped run logs at warning level and counts
    `idempotency_cleanup_capped_total`. Idempotent: a second run finds only
    what the first left.

    Args:
        dry_run: Count without deleting.
        db: The task's database session.

    Returns:
        The counts for the run record.
    """
    deleted, capped = await delete_expired_keys(
        db,
        timedelta(hours=runtime_setting(IDEMPOTENCY_RETENTION_HOURS, int)),
        batch_size=CLEANUP_BATCH_SIZE,
        max_batches=CLEANUP_MAX_BATCHES,
        dry_run=dry_run,
    )
    if capped and not dry_run:
        CLEANUP_CAPPED.inc()
    log = logger.warning if capped else logger.info
    log("idempotency.cleanup_done", deleted=deleted, capped=capped, dry_run=dry_run)
    return {"deleted": deleted, "capped": int(capped), "dry_run": int(dry_run)}
