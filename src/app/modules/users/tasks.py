"""Background tasks of the users module: its mails and the nightly cleanup.

Each mail task gets one row id only, is subscribed to an outbox topic of the
module and sends through `service.mail`; see
`documentation/authentication.md#emails`.
"""

from datetime import timedelta

from taskiq import Context, TaskiqDepends

from app.core import (
    TaskDbSession,
    already_processed,
    get_logger,
    record_delivery,
    runtime_setting,
    task,
)

logger = get_logger(__name__)

# UTC on every host: taskiq matches cron against `datetime.now(tz=UTC)` and
# shifts it only by `cron_offset` (taskiq 0.13, cli/scheduler/run.py).
CLEANUP_CRON = "0 3 * * *"


@task(task_name="users.send_token_email", retry_on_error=True)
async def send_token_email_task(
    token_id: str,
    db: TaskDbSession = TaskiqDepends(),
    context: Context = TaskiqDepends(),
) -> None:
    """Mail a fresh link for one open email token (email change); idempotent.

    Subscribed to `users.email_token_issued`; a redelivered message is skipped.

    Args:
        token_id: The email token's id as a string.
        db: The task's database session.
        context: The taskiq context; it carries the outbox message id.

    Raises:
        MailDeliveryError: Rendering or sending failed; the transient
            subclass is retried.
    """
    from app.modules.users import service  # noqa: PLC0415 - the package imports tasks

    if await already_processed(db, context):
        return
    await service.send_token_email(db, token_id)
    await record_delivery(db, context)


@task(task_name="users.send_account_locked_notice", retry_on_error=True)
async def send_account_locked_notice_task(
    user_id: str,
    db: TaskDbSession = TaskiqDepends(),
    context: Context = TaskiqDepends(),
) -> None:
    """Tell a user that failed logins locked the account, and until when.

    Subscribed to `users.account_locked`; a redelivered message is skipped.

    Args:
        user_id: The locked user's id as a string.
        db: The task's database session.
        context: The taskiq context; it carries the outbox message id.

    Raises:
        MailDeliveryError: Rendering or sending failed; the transient
            subclass is retried.
    """
    from app.modules.users import service  # noqa: PLC0415 - the package imports tasks

    if await already_processed(db, context):
        return
    await service.send_account_locked_notice(db, user_id)
    await record_delivery(db, context)


@task(task_name="users.send_email_change_requested_notice", retry_on_error=True)
async def send_email_change_requested_notice_task(
    token_id: str,
    db: TaskDbSession = TaskiqDepends(),
    context: Context = TaskiqDepends(),
) -> None:
    """Tell the account's address that an email change was requested.

    Subscribed to `users.email_change_requested`; a redelivered message is
    skipped.

    Args:
        token_id: The email-change token's id as a string.
        db: The task's database session.
        context: The taskiq context; it carries the outbox message id.

    Raises:
        MailDeliveryError: Rendering or sending failed; the transient
            subclass is retried.
    """
    from app.modules.users import service  # noqa: PLC0415 - the package imports tasks

    if await already_processed(db, context):
        return
    await service.send_email_change_notice(db, token_id, completed=False)
    await record_delivery(db, context)


@task(task_name="users.send_mfa_enabled_notice", retry_on_error=True)
async def send_mfa_enabled_notice_task(
    user_id: str,
    db: TaskDbSession = TaskiqDepends(),
    context: Context = TaskiqDepends(),
) -> None:
    """Tell a user that an MFA method was set up on the account.

    Subscribed to `users.mfa_enabled`; a redelivered message is skipped.

    Args:
        user_id: The account's id as a string.
        db: The task's database session.
        context: The taskiq context; it carries the outbox message id.

    Raises:
        MailDeliveryError: Rendering or sending failed; the transient
            subclass is retried.
    """
    from app.modules.users import service  # noqa: PLC0415 - the package imports tasks

    if await already_processed(db, context):
        return
    await service.send_security_notice(db, user_id, "mfa_enabled")
    await record_delivery(db, context)


@task(task_name="users.send_mfa_disabled_notice", retry_on_error=True)
async def send_mfa_disabled_notice_task(
    user_id: str,
    db: TaskDbSession = TaskiqDepends(),
    context: Context = TaskiqDepends(),
) -> None:
    """Tell a user that an MFA method was removed from the account.

    Subscribed to `users.mfa_disabled`; a redelivered message is skipped.

    Args:
        user_id: The account's id as a string.
        db: The task's database session.
        context: The taskiq context; it carries the outbox message id.

    Raises:
        MailDeliveryError: Rendering or sending failed; the transient
            subclass is retried.
    """
    from app.modules.users import service  # noqa: PLC0415 - the package imports tasks

    if await already_processed(db, context):
        return
    await service.send_security_notice(db, user_id, "mfa_disabled")
    await record_delivery(db, context)


@task(
    task_name="users.cleanup",
    retry_on_error=True,
    schedule=[{"cron": CLEANUP_CRON}],
)
async def cleanup_task(
    *, dry_run: bool = False, db: TaskDbSession = TaskiqDepends()
) -> dict[str, int]:
    """Delete ended sessions, closed email tokens and stale MFA setups.

    Idempotent; see `documentation/authentication.md#cleanup`.

    Args:
        dry_run: Count without deleting.
        db: The task's database session.

    Returns:
        The counts for the run record.
    """
    from app.modules.users import service  # noqa: PLC0415 - the package imports tasks

    retention_days = runtime_setting(service.CLEANUP_RETENTION_DAYS, int)
    result = await service.cleanup_ended_account_records(
        db, timedelta(days=retention_days), dry_run=dry_run
    )
    logger.info(
        "users.cleanup_done",
        sessions_deleted=result.sessions_deleted,
        email_tokens_deleted=result.email_tokens_deleted,
        pending_mfa_methods_deleted=result.pending_mfa_methods_deleted,
        capped=result.capped,
        retention_days=retention_days,
        dry_run=dry_run,
    )
    return {
        "sessions_deleted": result.sessions_deleted,
        "email_tokens_deleted": result.email_tokens_deleted,
        "pending_mfa_methods_deleted": result.pending_mfa_methods_deleted,
        "capped": int(result.capped),
        "dry_run": int(dry_run),
    }
