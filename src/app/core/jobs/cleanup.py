"""The daily cleanup of run records, dead letters and sent dispatches."""

import uuid
from datetime import timedelta

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.dml import ReturningDelete
from taskiq import TaskiqDepends

from app.core.jobs.models import DeadLetter, JobDispatch, JobRun
from app.core.logging import get_logger
from app.core.registry import DEAD_LETTER_RETENTION_DAYS, JOB_RUN_RETENTION_DAYS
from app.core.runtime.state import runtime_setting
from app.core.tasks import TaskDbSession, task

logger = get_logger(__name__)

CLEANUP_BATCH_SIZE = 1000
CLEANUP_MAX_BATCHES = 100


async def _delete_in_batches(
    db: AsyncSession, statement: ReturningDelete[uuid.UUID], *, dry_run: bool
) -> int:
    """Run a batch-limited DELETE ... RETURNING until it deletes a short batch.

    Commits each batch; a dry run keeps them all in one transaction, which
    the caller rolls back.
    """
    total = 0
    for _ in range(CLEANUP_MAX_BATCHES):
        deleted = len((await db.execute(statement)).all())
        if not dry_run:
            await db.commit()
        total += deleted
        if deleted < CLEANUP_BATCH_SIZE:
            break
    return total


async def delete_old_job_records(
    db: AsyncSession,
    *,
    run_retention: timedelta,
    dead_letter_retention: timedelta,
    dry_run: bool = False,
) -> dict[str, int]:
    """Delete old run records, sent dispatches and dead letters, batch by batch.

    Dead letters go open or resolved alike: their arguments name users.

    Args:
        db: The task's session; committed after every batch.
        run_retention: Age of the run records and sent dispatches that go.
        dead_letter_retention: Age of the dead letters that go.
        dry_run: Count what would go: the deletes run in one transaction
            that is rolled back at the end.

    Returns:
        The deleted rows per table.
    """
    runs = select(JobRun.id).where(JobRun.started_at < func.now() - run_retention)
    dispatches = select(JobDispatch.id).where(
        JobDispatch.dispatched_at < func.now() - run_retention
    )
    letters = select(DeadLetter.id).where(
        DeadLetter.created_at < func.now() - dead_letter_retention
    )
    counts = {
        "job_runs_deleted": await _delete_in_batches(
            db,
            delete(JobRun)
            .where(JobRun.id.in_(runs.limit(CLEANUP_BATCH_SIZE).scalar_subquery()))
            .returning(JobRun.id),
            dry_run=dry_run,
        ),
        "job_dispatches_deleted": await _delete_in_batches(
            db,
            delete(JobDispatch)
            .where(
                JobDispatch.id.in_(
                    dispatches.limit(CLEANUP_BATCH_SIZE).scalar_subquery()
                )
            )
            .returning(JobDispatch.id),
            dry_run=dry_run,
        ),
        "dead_letters_deleted": await _delete_in_batches(
            db,
            delete(DeadLetter)
            .where(
                DeadLetter.id.in_(letters.limit(CLEANUP_BATCH_SIZE).scalar_subquery())
            )
            .returning(DeadLetter.id),
            dry_run=dry_run,
        ),
    }
    if dry_run:
        await db.rollback()
    return counts


@task(
    task_name="maintenance.jobs_cleanup",
    retry_on_error=True,
    schedule=[{"cron": "53 4 * * *"}],
)
async def jobs_cleanup_task(
    *, dry_run: bool = False, db: TaskDbSession = TaskiqDepends()
) -> dict[str, int]:
    """Delete old run records, sent dispatches and dead letters, daily.

    The ages are `core.job_run_retention_days` and
    `core.dead_letter_retention_days`. Idempotent: a second run finds only
    what the first left.

    Args:
        dry_run: Count without deleting.
        db: The task's database session.

    Returns:
        The counts for the run record.
    """
    counts = await delete_old_job_records(
        db,
        run_retention=timedelta(days=runtime_setting(JOB_RUN_RETENTION_DAYS, int)),
        dead_letter_retention=timedelta(
            days=runtime_setting(DEAD_LETTER_RETENTION_DAYS, int)
        ),
        dry_run=dry_run,
    )
    logger.info("jobs.cleanup_done", dry_run=dry_run, **counts)
    return {**counts, "dry_run": int(dry_run)}
