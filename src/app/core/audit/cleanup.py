"""The daily retention of the audit trail: old chains and old client data."""

from taskiq import TaskiqDepends

from app.core.audit.chain import prune_chains, purge_pii
from app.core.config import get_settings
from app.core.logging import get_logger
from app.core.tasks import TaskDbSession, task

logger = get_logger(__name__)


@task(
    task_name="maintenance.audit_retention",
    retry_on_error=True,
    schedule=[{"cron": "23 4 * * *"}],
)
async def audit_retention_task(
    *, dry_run: bool = False, db: TaskDbSession = TaskiqDepends()
) -> dict[str, int]:
    """Delete old closed chains and old client data, daily.

    The ages are `AUDIT_RETENTION_DAYS` and `AUDIT_PII_RETENTION_DAYS`.
    Idempotent: a second run finds only what the first left.

    Args:
        dry_run: Count without deleting.
        db: The task's database session.

    Returns:
        The counts for the run record.
    """
    settings = get_settings()
    pii = await purge_pii(db, settings.AUDIT_PII_RETENTION_DAYS, dry_run=dry_run)
    events = await prune_chains(db, settings.AUDIT_RETENTION_DAYS, dry_run=dry_run)
    logger.info(
        "audit.retention_done", events_deleted=events, pii_deleted=pii, dry_run=dry_run
    )
    return {"events_deleted": events, "pii_deleted": pii, "dry_run": int(dry_run)}
