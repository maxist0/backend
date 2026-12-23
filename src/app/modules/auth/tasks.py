"""Background tasks of the auth module: the mails of its flows and a cleanup.

Each mail task gets one row id only, is subscribed to an outbox topic of the
module and sends through the users module, which owns the tokens and the
templates; see `documentation/authentication.md#emails`.
"""

from taskiq import Context, TaskiqDepends

from app.core import (
    TaskDbSession,
    already_processed,
    get_logger,
    record_delivery,
    task,
)
from app.modules.users.service import (
    send_email_change_notice,
    send_security_notice,
    send_token_email,
)

logger = get_logger(__name__)

# UTC on every host: taskiq matches cron against `datetime.now(tz=UTC)` and
# shifts it only by `cron_offset` (taskiq 0.13, cli/scheduler/run.py).
CLEANUP_CRON = "0 3 * * *"


@task(task_name="auth.send_token_email", retry_on_error=True)
async def send_token_email_task(
    token_id: str,
    db: TaskDbSession = TaskiqDepends(),
    context: Context = TaskiqDepends(),
) -> None:
    """Mail a fresh link for one open email token (verification, reset).

    Subscribed to `auth.email_token_issued`; a redelivered message is skipped.

    Args:
        token_id: The email token's id as a string.
        db: The task's database session.
        context: The taskiq context; it carries the outbox message id.

    Raises:
        MailDeliveryError: Rendering or sending failed; the transient
            subclass is retried.
    """
    if await already_processed(db, context):
        return
    await send_token_email(db, token_id)
    await record_delivery(db, context)


@task(task_name="auth.send_email_change_completed_notice", retry_on_error=True)
async def send_email_change_completed_notice_task(
    token_id: str,
    db: TaskDbSession = TaskiqDepends(),
    context: Context = TaskiqDepends(),
) -> None:
    """Tell the old address that the account's email address was changed.

    Subscribed to `auth.email_change_completed`; a redelivered message is
    skipped.

    Args:
        token_id: The redeemed email-change token's id as a string.
        db: The task's database session.
        context: The taskiq context; it carries the outbox message id.

    Raises:
        MailDeliveryError: Rendering or sending failed; the transient
            subclass is retried.
    """
    if await already_processed(db, context):
        return
    await send_email_change_notice(db, token_id, completed=True)
    await record_delivery(db, context)


@task(task_name="auth.send_recovery_code_used_notice", retry_on_error=True)
async def send_recovery_code_used_notice_task(
    user_id: str,
    db: TaskDbSession = TaskiqDepends(),
    context: Context = TaskiqDepends(),
) -> None:
    """Tell a user that a recovery code was used to sign in.

    Subscribed to `auth.recovery_code_used`; a redelivered message is skipped.

    Args:
        user_id: The account's id as a string.
        db: The task's database session.
        context: The taskiq context; it carries the outbox message id.

    Raises:
        MailDeliveryError: Rendering or sending failed; the transient
            subclass is retried.
    """
    if await already_processed(db, context):
        return
    await send_security_notice(db, user_id, "recovery_code_used")
    await record_delivery(db, context)


@task(
    task_name="auth.cleanup",
    retry_on_error=True,
    schedule=[{"cron": CLEANUP_CRON}],
)
async def cleanup_task(
    *, dry_run: bool = False, db: TaskDbSession = TaskiqDepends()
) -> dict[str, int]:
    """Delete login challenges that expired or were used.

    Idempotent; see `documentation/authentication.md#cleanup`.

    Args:
        dry_run: Count without deleting.
        db: The task's database session.

    Returns:
        The counts for the run record.
    """
    from app.modules.auth import service  # noqa: PLC0415 - the package imports tasks

    deleted, capped = await service.cleanup_ended_login_challenges(db, dry_run=dry_run)
    logger.info(
        "auth.cleanup_done",
        login_challenges_deleted=deleted,
        capped=capped,
        dry_run=dry_run,
    )
    return {
        "login_challenges_deleted": deleted,
        "capped": int(capped),
        "dry_run": int(dry_run),
    }
