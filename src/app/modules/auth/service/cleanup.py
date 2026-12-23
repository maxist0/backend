"""Periodic cleanup of ended login challenges."""

from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.auth import crud

# Rows per delete statement, one transaction each; see
# `documentation/authentication.md#cleanup`.
CLEANUP_BATCH_SIZE = 1_000
# Batches per run: far below the broker's redelivery idle time.
CLEANUP_MAX_BATCHES = 100


async def cleanup_ended_login_challenges(
    db: AsyncSession,
    *,
    batch_size: int = CLEANUP_BATCH_SIZE,
    max_batches: int = CLEANUP_MAX_BATCHES,
    dry_run: bool = False,
) -> tuple[int, bool]:
    """Delete expired or used login challenges, one transaction per batch.

    Args:
        db: The task's session; committed after every batch.
        batch_size: Rows per delete statement.
        max_batches: Batches in this run.
        dry_run: Count only: the batches run in one transaction that is
            rolled back.

    Returns:
        The deleted rows, and whether the run stopped at `max_batches`.
    """
    total = 0
    capped = True
    for _ in range(max_batches):
        deleted = await crud.delete_ended_login_challenges(db, batch_size)
        if not dry_run:
            await db.commit()
        total += deleted
        if deleted < batch_size:
            capped = False
            break
    if dry_run:
        await db.rollback()
    return total, capped
