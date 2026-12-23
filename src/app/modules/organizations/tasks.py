"""Background tasks of the organizations module: the invitation mail and a cleanup.

The mail task gets the invitation's id only and gives the token its value in
the worker; see documentation/organizations.md#invitations.
"""

from taskiq import Context, TaskiqDepends

from app.core import (
    TaskDbSession,
    already_processed,
    get_logger,
    record_delivery,
    task,
)

logger = get_logger(__name__)

# UTC on every host: taskiq matches cron against `datetime.now(tz=UTC)` and
# shifts it only by `cron_offset` (taskiq 0.13, cli/scheduler/run.py).
CLEANUP_CRON = "30 3 * * *"


@task(task_name="organizations.send_invitation", retry_on_error=True)
async def send_invitation_task(
    invitation_id: str,
    db: TaskDbSession = TaskiqDepends(),
    context: Context = TaskiqDepends(),
) -> None:
    """Mail a fresh link for one open invitation.

    Subscribed to `organizations.invitation_created`; a redelivered message
    is skipped.

    Args:
        invitation_id: The invitation's id as a string.
        db: The task's database session.
        context: The taskiq context; it carries the outbox message id.

    Raises:
        MailDeliveryError: Rendering or sending failed; the transient
            subclass is retried.
    """
    from app.modules.organizations import service  # noqa: PLC0415 - the package imports tasks

    if await already_processed(db, context):
        return
    await service.send_invitation_mail(db, invitation_id)
    await record_delivery(db, context)


@task(
    task_name="organizations.cleanup_invitations",
    retry_on_error=True,
    schedule=[{"cron": CLEANUP_CRON}],
)
async def cleanup_invitations_task(
    *, dry_run: bool = False, db: TaskDbSession = TaskiqDepends()
) -> dict[str, int]:
    """Delete invitations that ended or expired more than 30 days ago.

    Idempotent; see documentation/organizations.md#invitations.

    Args:
        dry_run: Count without deleting.
        db: The task's database session.

    Returns:
        The counts for the run record.
    """
    from app.modules.organizations import service  # noqa: PLC0415 - the package imports tasks

    deleted, capped = await service.cleanup_invitations(db, dry_run=dry_run)
    logger.info(
        "organizations.invitations_cleaned",
        deleted=deleted,
        capped=capped,
        dry_run=dry_run,
    )
    return {"deleted": deleted, "capped": int(capped), "dry_run": int(dry_run)}
