"""Queries of `job_runs`."""

import uuid
from collections.abc import Collection
from datetime import datetime
from typing import NamedTuple

from sqlalchemy import func, literal_column, select
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import JobRun, JobRunStatus, Pagination, paginate

# The runs a dead letter exists for; "failed" in every figure.
FINAL_FAILURES = (
    JobRunStatus.FAILED,
    JobRunStatus.TIMED_OUT,
    JobRunStatus.DEAD_LETTERED,
)
# Runs that never started the task's code; they have no meaningful duration.
SKIPPED = (JobRunStatus.SKIPPED_DISABLED, JobRunStatus.SKIPPED_PAUSED)
# The attempts of one message a timeline shows.
MESSAGE_RUNS_LIMIT = 100


class HourCounts(NamedTuple):
    """The finished runs of one hour."""

    hour: datetime
    succeeded: int
    failed: int


class TaskStatsRow(NamedTuple):
    """One task's figures in a period."""

    task_name: str
    runs: int
    succeeded: int
    failed: int
    p50_ms: float | None
    p95_ms: float | None
    last_success_at: datetime | None
    last_failure_at: datetime | None


async def list_runs(
    db: AsyncSession,
    page: Pagination,
    *,
    task_name: str | None,
    status: JobRunStatus | None,
    started_from: datetime | None,
    started_to: datetime | None,
) -> tuple[list[JobRun], str | None]:
    """One page of runs, newest first, with the filters that are set."""
    statement = select(JobRun)
    if task_name is not None:
        statement = statement.where(JobRun.task_name == task_name)
    if status is not None:
        statement = statement.where(JobRun.status == status)
    if started_from is not None:
        statement = statement.where(JobRun.started_at >= started_from)
    if started_to is not None:
        statement = statement.where(JobRun.started_at < started_to)
    return await paginate(db, statement, key=JobRun.id, page=page)


async def get_run(db: AsyncSession, run_id: uuid.UUID) -> JobRun | None:
    """The run with this id."""
    return await db.get(JobRun, run_id)


async def runs_of_message(db: AsyncSession, task_id: str) -> list[JobRun]:
    """The runs of one task message, oldest first."""
    rows = await db.scalars(
        select(JobRun)
        .where(JobRun.task_id == task_id)
        .order_by(JobRun.started_at, JobRun.id)
        .limit(MESSAGE_RUNS_LIMIT)
    )
    return list(rows.all())


async def last_runs(db: AsyncSession, task_names: Collection[str]) -> dict[str, JobRun]:
    """The latest run of each task in `task_names` that has one."""
    if not task_names:
        return {}
    rows = await db.scalars(
        select(JobRun)
        .where(JobRun.task_name.in_(task_names))
        .ext(distinct_on(JobRun.task_name))
        .order_by(JobRun.task_name, JobRun.started_at.desc())
    )
    return {row.task_name: row for row in rows.all()}


async def hourly_counts(db: AsyncSession, since: datetime) -> list[HourCounts]:
    """Succeeded and failed runs per hour since `since`; empty hours are left out."""
    # Inline literals, so the SELECT and the GROUP BY render the same expression.
    hour = func.date_trunc(
        literal_column("'hour'"), JobRun.started_at, literal_column("'UTC'")
    )
    rows = await db.execute(
        select(
            hour,
            func.count().filter(JobRun.status == JobRunStatus.SUCCEEDED),
            func.count().filter(JobRun.status.in_(FINAL_FAILURES)),
        )
        .where(JobRun.started_at >= since)
        .group_by(hour)
    )
    return [HourCounts(*row) for row in rows.all()]


async def task_stats(db: AsyncSession, since: datetime) -> dict[str, TaskStatsRow]:
    """Each task's figures over the runs started since `since`."""
    ran = JobRun.status.not_in(SKIPPED)
    succeeded = JobRun.status == JobRunStatus.SUCCEEDED
    failed = JobRun.status.in_(FINAL_FAILURES)
    rows = await db.execute(
        select(
            JobRun.task_name,
            func.count(),
            func.count().filter(succeeded),
            func.count().filter(failed),
            func.percentile_cont(0.5).within_group(JobRun.duration_ms).filter(ran),
            func.percentile_cont(0.95).within_group(JobRun.duration_ms).filter(ran),
            func.max(JobRun.finished_at).filter(succeeded),
            func.max(JobRun.finished_at).filter(failed),
        )
        .where(JobRun.started_at >= since)
        .group_by(JobRun.task_name)
    )
    return {row[0]: TaskStatsRow(*row) for row in rows.all()}
