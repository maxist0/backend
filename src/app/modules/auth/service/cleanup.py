"""Periodic cleanup of ended sessions and closed email tokens."""

from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.auth import crud

# Rows per delete statement of the cleanup, each batch its own transaction:
# short row locks and a bounded amount of WAL per commit, also when a large
# backlog is cleaned up the first time.
CLEANUP_BATCH_SIZE = 1_000
# Batches per table and run (100,000 rows). Each batch takes milliseconds,
# so a run stays far below the broker's 600 s redelivery idle time, after
# which another worker would start the same run; a larger backlog is
# finished by the following nights.
CLEANUP_MAX_BATCHES = 100


@dataclass(frozen=True)
class CleanupResult:
    """What one cleanup run deleted, and whether it stopped at the cap."""

    sessions_deleted: int
    email_tokens_deleted: int
    capped: bool


async def cleanup_ended_auth_records(
    db: AsyncSession,
    retention: timedelta,
    *,
    batch_size: int = CLEANUP_BATCH_SIZE,
    max_batches: int = CLEANUP_MAX_BATCHES,
) -> CleanupResult:
    """Delete ended sessions and closed email tokens older than `retention`.

    A session counts as ended when its family has ended
    (`crud.delete_ended_sessions`), so a rotated token stays detectable
    while its family can still be refreshed. Sessions first, then email
    tokens, each in batches of `batch_size` rows
    with one transaction per batch, until a batch comes back short or
    `max_batches` batches ran; the next run continues. No user row is
    locked, and rows locked by others are skipped, so the cleanup never
    waits on a request; a skipped row goes in the next run. The audit log
    is not touched.

    Args:
        db: The task's session; committed after every batch.
        retention: How long a row is kept after it ended or last changed.
        batch_size: Rows per delete statement.
        max_batches: Batches per table in this run.

    Returns:
        The deleted rows per table, and whether a table hit `max_batches`.
    """
    totals: list[int] = []
    capped = False
    for delete_batch in (crud.delete_ended_sessions, crud.delete_closed_email_tokens):
        total = 0
        for _ in range(max_batches):
            deleted = await delete_batch(db, retention, batch_size)
            await db.commit()
            total += deleted
            if deleted < batch_size:
                break
        else:
            capped = True
        totals.append(total)
    return CleanupResult(
        sessions_deleted=totals[0], email_tokens_deleted=totals[1], capped=capped
    )
