"""Periodic deletion of invitations that can no longer be accepted."""

from datetime import timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.organizations import crud

# An invitation is kept this long after it ended or expired: the address may
# belong to someone who never signs up.
INVITATION_RETENTION = timedelta(days=30)
# Rows per delete statement, one transaction each, and batches per run.
CLEANUP_BATCH_SIZE = 1_000
CLEANUP_MAX_BATCHES = 100


async def cleanup_invitations(
    db: AsyncSession,
    *,
    batch_size: int = CLEANUP_BATCH_SIZE,
    max_batches: int = CLEANUP_MAX_BATCHES,
) -> tuple[int, bool]:
    """Delete old ended or expired invitations in batches, one transaction each.

    Args:
        db: The task's session; committed after every batch.
        batch_size: Rows per delete statement.
        max_batches: Batches in this run.

    Returns:
        The number of deleted invitations, and whether the run hit `max_batches`.
    """
    total = 0
    for _ in range(max_batches):
        deleted = await crud.delete_old_invitations(
            db, INVITATION_RETENTION, batch_size
        )
        await db.commit()
        total += deleted
        if deleted < batch_size:
            return total, False
    return total, True
