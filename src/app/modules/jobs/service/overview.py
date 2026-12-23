"""The overview: queue, outbox, dead letters, figures, workers and scheduler."""

from collections.abc import Sequence
from datetime import datetime, timedelta

import redis.asyncio as redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import (
    QueueState,
    get_logger,
    oldest_unpublished_age,
    read_queue_state,
    unpublished_count,
    utcnow,
)
from app.modules.jobs import crud
from app.modules.jobs.schemas import (
    JobsOverviewResponse,
    OutboxResponse,
    QueueResponse,
    RunningTaskResponse,
    SchedulerInstanceResponse,
    SchedulerResponse,
    ThroughputBucket,
    WorkerResponse,
)

logger = get_logger(__name__)

THROUGHPUT_HOURS = 24


def throughput(
    counts: Sequence[crud.HourCounts], now: datetime
) -> list[ThroughputBucket]:
    """The last `THROUGHPUT_HOURS` hours up to `now`'s, oldest first; empty hours are 0.

    Args:
        counts: The hours that had runs.
        now: An aware datetime in UTC.

    Returns:
        One bucket per hour.
    """
    current = now.replace(minute=0, second=0, microsecond=0)
    by_hour = {row.hour: row for row in counts}
    buckets: list[ThroughputBucket] = []
    for back in range(THROUGHPUT_HOURS - 1, -1, -1):
        hour = current - timedelta(hours=back)
        row = by_hour.get(hour)
        buckets.append(
            ThroughputBucket(
                hour=hour,
                succeeded=0 if row is None else row.succeeded,
                failed=0 if row is None else row.failed,
            )
        )
    return buckets


def failure_rate(buckets: Sequence[ThroughputBucket]) -> float:
    """Failed runs among the finished runs of the buckets; 0 without runs."""
    succeeded = sum(bucket.succeeded for bucket in buckets)
    failed = sum(bucket.failed for bucket in buckets)
    finished = succeeded + failed
    return failed / finished if finished else 0.0


def _queue_parts(
    state: QueueState,
) -> tuple[QueueResponse, list[WorkerResponse], SchedulerResponse]:
    queue = QueueResponse(
        length=state.length,
        in_flight=state.in_flight,
        oldest_idle_seconds=state.oldest_idle_seconds,
        retries_waiting=state.retries_waiting,
        next_retry_at=state.next_retry_at,
    )
    workers = [
        WorkerResponse(
            id=worker.id,
            host=worker.host,
            pid=worker.pid,
            version=worker.version,
            started_at=worker.started_at,
            running=[
                RunningTaskResponse(task_name=run.task_name, started_at=run.started_at)
                for run in worker.running
            ],
            processed=worker.processed,
            failed=worker.failed,
        )
        for worker in state.workers
    ]
    scheduler = SchedulerResponse(
        instances=[
            SchedulerInstanceResponse(
                id=instance.id, last_tick_at=instance.last_tick_at
            )
            for instance in state.schedulers
        ],
        warning=state.scheduler_warning,
    )
    return queue, workers, scheduler


async def jobs_overview(db: AsyncSession, client: redis.Redis) -> JobsOverviewResponse:
    """The state of the background work, from the broker's Redis and PostgreSQL.

    Args:
        db: The request's session.
        client: The broker's Redis (`StateRedis`).

    Returns:
        The overview; while the broker's Redis is unreachable, with
        `state_available` false and no queue, workers or scheduler.
    """
    queue: QueueResponse | None = None
    workers: list[WorkerResponse] | None = None
    scheduler: SchedulerResponse | None = None
    try:
        state = await read_queue_state(client)
    except redis.RedisError as exc:
        logger.warning("jobs.queue_state_unavailable", error_type=type(exc).__name__)
    else:
        queue, workers, scheduler = _queue_parts(state)
    now = utcnow()
    since = now.replace(minute=0, second=0, microsecond=0) - timedelta(
        hours=THROUGHPUT_HOURS - 1
    )
    buckets = throughput(await crud.hourly_counts(db, since), now)
    return JobsOverviewResponse(
        state_available=queue is not None,
        queue=queue,
        outbox=OutboxResponse(
            unpublished=await unpublished_count(db),
            oldest_age_seconds=await oldest_unpublished_age(db),
        ),
        dead_letters_open=await crud.open_count(db),
        failure_rate_24h=failure_rate(buckets),
        throughput=buckets,
        workers=workers,
        scheduler=scheduler,
    )
