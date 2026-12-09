"""Periodic cleanup of ended sessions and closed email tokens."""

from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.auth import crud

# Rows per delete statement, one transaction each; see
# `documentation/authentication.md#cleanup`.
CLEANUP_BATCH_SIZE = 1_000
# Batches per table and run: far below the broker's redelivery idle time.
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

    Sessions first, then email tokens, in batches with one transaction each.
    See `documentation/authentication.md#cleanup`.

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
