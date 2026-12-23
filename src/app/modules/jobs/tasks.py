"""Background task of the jobs module: the end of expired pauses."""

from taskiq import TaskiqDepends

from app.core import TaskDbSession, get_logger, task
from app.modules.jobs.service import finish_expired_pauses

logger = get_logger(__name__)

# UTC on every host. A pause past its `until` already stops counting in
# every process (`is_paused`); this only deletes it and records its end.
END_EXPIRED_PAUSES_CRON = "*/5 * * * *"


@task(
    task_name="jobs.end_expired_pauses",
    schedule=[{"cron": END_EXPIRED_PAUSES_CRON}],
)
async def end_expired_pauses_task(
    db: TaskDbSession = TaskiqDepends(),
) -> dict[str, int]:
    """Delete the pauses past their `until` and record `jobs.schedule_resumed` for each.

    Idempotent: a second run finds nothing left to end.

    Args:
        db: The task's database session.

    Returns:
        The count for the run record.
    """
    ended = await finish_expired_pauses(db)
    if ended:
        logger.info("jobs.pauses_expired", pauses_ended=ended)
    return {"pauses_ended": ended}
