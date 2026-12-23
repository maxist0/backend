"""Periodic cleanup of ended sessions, closed email tokens and stale MFA setups."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.users import crud

# Rows per delete statement, one transaction each; see
# `documentation/authentication.md#cleanup`.
CLEANUP_BATCH_SIZE = 1_000
# Batches per table and run: far below the broker's redelivery idle time.
CLEANUP_MAX_BATCHES = 100
# An authenticator setup not confirmed within this time is deleted.
PENDING_MFA_LIFETIME = timedelta(days=1)


@dataclass(frozen=True)
class CleanupResult:
    """What one cleanup run deleted, and whether it stopped at the cap."""

    sessions_deleted: int
    email_tokens_deleted: int
    pending_mfa_methods_deleted: int
    capped: bool


async def cleanup_ended_account_records(
    db: AsyncSession,
    retention: timedelta,
    *,
    batch_size: int = CLEANUP_BATCH_SIZE,
    max_batches: int = CLEANUP_MAX_BATCHES,
    dry_run: bool = False,
) -> CleanupResult:
    """Delete ended account rows in batches with one transaction each.

    Sessions and closed email tokens older than `retention`, and MFA setups
    never confirmed within a day. See `documentation/authentication.md#cleanup`.

    Args:
        db: The task's session; committed after every batch.
        retention: How long a session or email token is kept after it ended
            or last changed.
        batch_size: Rows per delete statement.
        max_batches: Batches per table in this run.
        dry_run: Count only: the batches run in one transaction that is
            rolled back.

    Returns:
        The deleted rows per table, and whether a table hit `max_batches`.
    """
    deleters: tuple[Callable[[], Awaitable[int]], ...] = (
        lambda: crud.delete_ended_sessions(db, retention, batch_size),
        lambda: crud.delete_closed_email_tokens(db, retention, batch_size),
        lambda: crud.delete_stale_pending_mfa_methods(
            db, PENDING_MFA_LIFETIME, batch_size
        ),
    )
    totals: list[int] = []
    capped = False
    for delete_batch in deleters:
        total = 0
        for _ in range(max_batches):
            deleted = await delete_batch()
            if not dry_run:
                await db.commit()
            total += deleted
            if deleted < batch_size:
                break
        else:
            capped = True
        totals.append(total)
    if dry_run:
        await db.rollback()
    return CleanupResult(
        sessions_deleted=totals[0],
        email_tokens_deleted=totals[1],
        pending_mfa_methods_deleted=totals[2],
        capped=capped,
    )
