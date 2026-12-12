"""The account's mails: what the tasks read in the worker, and the sending.

The tasks of the users and the auth module call `send_*` with one row id;
see `documentation/authentication.md#emails`.
"""

import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import (
    ActorType,
    Settings,
    get_logger,
    get_mailer,
    get_settings,
    hash_token,
    mail_delivery_error,
    send_templated_email,
    utcnow,
)
from app.modules.users import crud
from app.modules.users.models import EmailTokenPurpose
from app.modules.users.service._shared import AuditEventType, audit

logger = get_logger(__name__)

# At most one account-locked mail per user in this time; see
# `documentation/authentication.md#emails`.
_LOCK_NOTICE_INTERVAL = timedelta(hours=24)


@dataclass(frozen=True)
class TokenEmail:
    """What the mail task needs to send one token email."""

    user_id: uuid.UUID
    purpose: EmailTokenPurpose
    recipient: str
    username: str
    token: str


async def prepare_token_email(
    db: AsyncSession, token_id: uuid.UUID
) -> TokenEmail | None:
    """Give one open email token a fresh value for one mail.

    One transaction under the token's row lock. See
    `documentation/authentication.md#emails`.

    Args:
        db: The task's session; committed or rolled back here.
        token_id: The token the request created.

    Returns:
        Owner, purpose, recipient, username and raw token, or None if
        nothing must be sent. The recipient is the stored address, or the
        requested new address for an email change.
    """
    token = await crud.lock_open_email_token(db, token_id)
    user = await crud.get_user_by_id(db, token.user_id) if token else None
    if token is None or user is None:
        await db.rollback()
        logger.info("email.not_sent", token_id=str(token_id), reason="no_open_token")
        return None
    user_id, purpose = token.user_id, token.purpose

    skip_reason: str | None = None
    if not user.is_active or user.is_admin_locked():
        skip_reason = "account_blocked"
    elif purpose is EmailTokenPurpose.VERIFY_EMAIL and user.is_email_verified:
        skip_reason = "already_verified"
    elif purpose is EmailTokenPurpose.CHANGE_EMAIL and not token.new_email:
        skip_reason = "no_new_email"
    if skip_reason is not None:
        await crud.invalidate_email_token(db, token.id)
        await db.commit()
        logger.info(
            "email.not_sent",
            token_id=str(token_id),
            user_id=str(user_id),
            purpose=purpose.value,
            reason=skip_reason,
        )
        return None

    raw_token = secrets.token_urlsafe(32)
    await crud.set_email_token_hash(db, token.id, hash_token(raw_token))
    await db.commit()
    recipient = (
        token.new_email
        if purpose is EmailTokenPurpose.CHANGE_EMAIL and token.new_email
        else user.email
    )
    return TokenEmail(
        user_id=user_id,
        purpose=purpose,
        recipient=recipient,
        username=user.username,
        token=raw_token,
    )


@dataclass(frozen=True)
class AccountLockedNotice:
    """What the lock notice task needs to tell a user about a timed lock."""

    user_id: uuid.UUID
    recipient: str
    username: str
    locked_until: datetime


async def prepare_account_locked_notice(
    db: AsyncSession, user_id: uuid.UUID
) -> AccountLockedNotice | None:
    """Decide whether to tell a user that failed passwords locked the account.

    Only reads. See `documentation/authentication.md#emails` for the skip
    reasons and the throttle.

    Args:
        db: The task's session; its read transaction ends here.
        user_id: The account a failed password locked.

    Returns:
        Recipient (the account's address), username and the end of the
        lock, or None if nothing must be sent.
    """
    user = await crud.get_user_by_id(db, user_id)
    skip_reason: str | None = None
    if user is None:
        skip_reason = "no_user"
    elif not user.is_active:
        skip_reason = "account_inactive"
    elif not user.is_email_verified:
        skip_reason = "unverified_address"
    elif user.is_admin_locked():
        skip_reason = "admin_locked"
    elif not user.is_lock_active():
        skip_reason = "not_locked"
    elif (
        user.lock_notice_sent_at is not None
        and user.lock_notice_sent_at > utcnow() - _LOCK_NOTICE_INTERVAL
    ):
        skip_reason = "recently_notified"
    notice: AccountLockedNotice | None = None
    if user is not None and user.locked_until is not None and skip_reason is None:
        notice = AccountLockedNotice(
            user_id=user.id,
            recipient=user.email,
            username=user.username,
            locked_until=user.locked_until,
        )
    # After reading the user: a rollback expires loaded rows.
    await db.rollback()
    if notice is None:
        logger.info(
            "email.not_sent",
            user_id=str(user_id),
            purpose="account_locked",
            reason=skip_reason,
        )
    return notice


async def record_account_locked_notice(
    db: AsyncSession, notice: AccountLockedNotice
) -> None:
    """Record and audit a sent lock notice; it throttles the next one. Commits."""
    await crud.mark_lock_notice_sent(db, notice.user_id)
    await audit(
        db,
        AuditEventType.ACCOUNT_LOCKED_NOTICE_SENT,
        notice.user_id,
        details={"locked_until": notice.locked_until.isoformat()},
        actor=ActorType.SYSTEM,
    )
    await db.commit()


@dataclass(frozen=True)
class EmailChangeNotice:
    """What a notice task needs to tell the old address about an email change."""

    user_id: uuid.UUID
    recipient: str
    username: str


async def prepare_email_change_notice(
    db: AsyncSession, token_id: uuid.UUID, *, completed: bool
) -> EmailChangeNotice | None:
    """Find the old address to tell about an email change.

    Only reads. See `documentation/authentication.md#emails` for the
    recipient and the skip reasons.

    Args:
        db: The task's session; its read transaction ends here.
        token_id: The email-change token the request created.
        completed: True for the notice after the confirmation.

    Returns:
        Owner, recipient and username, or None if nothing must be sent.
    """
    token = await crud.get_email_token(db, token_id)
    user = await crud.get_user_by_id(db, token.user_id) if token else None
    skip_reason: str | None = None
    notice: EmailChangeNotice | None = None
    if token is None or token.purpose is not EmailTokenPurpose.CHANGE_EMAIL:
        skip_reason = "no_token"
    elif user is None:
        skip_reason = "no_user"
    elif not user.is_active:
        skip_reason = "account_inactive"
    elif token.used_at is not None and (
        token.previous_email is not None or user.email == token.new_email
    ):
        # Confirmed. Without `previous_email` the replaced address was
        # unverified.
        if token.previous_email is None:
            skip_reason = "unverified_address"
        else:
            notice = EmailChangeNotice(
                user_id=user.id,
                recipient=token.previous_email,
                username=user.username,
            )
    elif completed:
        skip_reason = "not_completed"
    elif not user.is_email_verified:
        skip_reason = "unverified_address"
    else:
        notice = EmailChangeNotice(
            user_id=user.id, recipient=user.email, username=user.username
        )
    # After reading the rows: a rollback expires loaded rows.
    await db.rollback()
    if notice is None:
        logger.info(
            "email.not_sent",
            token_id=str(token_id),
            purpose="email_change_completed" if completed else "email_change_requested",
            reason=skip_reason,
        )
    return notice


@dataclass(frozen=True)
class SecurityNotice:
    """What a notice task needs to tell a user about an MFA change."""

    user_id: uuid.UUID
    recipient: str
    username: str


async def prepare_security_notice(
    db: AsyncSession, user_id: uuid.UUID, purpose: str
) -> SecurityNotice | None:
    """Find the address to tell about a change of the MFA setup.

    Only reads; skips a gone or inactive account and an unverified address.
    See `documentation/authentication.md#emails`.

    Args:
        db: The task's session; its read transaction ends here.
        user_id: The account the change concerns.
        purpose: The notice, for the log (`mfa_enabled`, ...).

    Returns:
        Recipient and username, or None if nothing must be sent.
    """
    user = await crud.get_user_by_id(db, user_id)
    skip_reason: str | None = None
    notice: SecurityNotice | None = None
    if user is None:
        skip_reason = "no_user"
    elif not user.is_active:
        skip_reason = "account_inactive"
    elif not user.is_email_verified:
        skip_reason = "unverified_address"
    else:
        notice = SecurityNotice(
            user_id=user.id, recipient=user.email, username=user.username
        )
    # After reading the user: a rollback expires loaded rows.
    await db.rollback()
    if notice is None:
        logger.info(
            "email.not_sent", user_id=str(user_id), purpose=purpose, reason=skip_reason
        )
    return notice


TEMPLATE_DIR = Path(__file__).resolve().parent.parent / "templates"


@dataclass(frozen=True)
class _TokenMail:
    subject: str
    template_name: str
    # Template variable that holds the link.
    url_variable: str


_TOKEN_MAILS = {
    EmailTokenPurpose.VERIFY_EMAIL: _TokenMail(
        "Verify your email address", "verify_email.html", "verify_url"
    ),
    EmailTokenPurpose.RESET_PASSWORD: _TokenMail(
        "Reset your password", "reset_password.html", "reset_url"
    ),
    EmailTokenPurpose.CHANGE_EMAIL: _TokenMail(
        "Confirm your new email address", "confirm_email_change.html", "confirm_url"
    ),
}

ACCOUNT_LOCKED_SUBJECT = "Your account has been locked"
EMAIL_CHANGE_REQUESTED_SUBJECT = "A change of your email address was requested"
EMAIL_CHANGE_COMPLETED_SUBJECT = "Your email address was changed"


@dataclass(frozen=True)
class _SecurityMail:
    subject: str
    template_name: str


# The notices about MFA, by purpose (the log's `purpose`).
_SECURITY_MAILS = {
    "mfa_enabled": _SecurityMail(
        "Two-step verification was turned on", "mfa_enabled.html"
    ),
    "mfa_disabled": _SecurityMail(
        "Two-step verification was turned off", "mfa_disabled.html"
    ),
    "recovery_code_used": _SecurityMail(
        "A recovery code was used to sign in", "recovery_code_used.html"
    ),
}


def token_link(settings: Settings, purpose: EmailTokenPurpose, token: str) -> str:
    """Build the absolute frontend link that carries an email token.

    Verification and email-change links open the same page.

    Args:
        settings: Settings with `FRONTEND_URL` and the frontend paths.
        purpose: The token's purpose; it selects the page.
        token: The raw token; URL-encoded in the query string.

    Returns:
        `{FRONTEND_URL}{path}?token=<token>`.
    """
    path = (
        settings.FRONTEND_RESET_PASSWORD_PATH
        if purpose is EmailTokenPurpose.RESET_PASSWORD
        else settings.FRONTEND_VERIFY_EMAIL_PATH
    )
    return f"{settings.FRONTEND_URL.rstrip('/')}{path}?{urlencode({'token': token})}"


def lock_end_text(locked_until: datetime, now: datetime) -> str:
    """Format the end of a lock for the mail, rounded up to the minute.

    Args:
        locked_until: End of the lock, timezone-aware.
        now: The current time, timezone-aware.

    Returns:
        The end of the lock in UTC, for example `00:10 UTC on 2026-11-18`.
    """
    end = locked_until.astimezone(UTC)
    if end.second or end.microsecond:
        end = end.replace(second=0, microsecond=0) + timedelta(minutes=1)
    text = f"{end:%H:%M} UTC"
    if end.date() != now.astimezone(UTC).date():
        text += f" on {end:%Y-%m-%d}"
    return text


async def _send(
    log: structlog.stdlib.BoundLogger,
    to: str,
    subject: str,
    template_name: str,
    # Any: arbitrary Jinja2 template variables.
    context: dict[str, Any],
) -> bool:
    """Render and send one mail of this module and log the outcome.

    Returns:
        True once the mail is handed to the SMTP server, False when mail is
        not configured.

    Raises:
        MailDeliveryError: Rendering or sending failed; the transient
            subclass is retried.
    """
    try:
        sent = await send_templated_email(
            to=to,
            subject=subject,
            template_name=template_name,
            context=context,
            template_dir=TEMPLATE_DIR,
        )
    except Exception as exc:  # noqa: BLE001 - every failure leaves as MailDeliveryError
        # Only the type: SMTP errors can echo the recipient address.
        log.error("email.send_failed", error_type=type(exc).__name__)
        raise mail_delivery_error(exc) from None
    if sent:
        log.info("email.sent")
    else:
        log.warning("email.not_sent", reason="mail_not_configured")
    return sent


async def send_token_email(db: AsyncSession, token_id: str) -> None:
    """Re-key one open email token and mail its link."""
    log = logger.bind(token_id=token_id)
    if get_mailer() is None:
        log.warning("email.not_sent", reason="mail_not_configured")
        return

    mail = await prepare_token_email(db, uuid.UUID(token_id))
    if mail is None:
        return

    log = log.bind(user_id=str(mail.user_id), purpose=mail.purpose.value)
    spec = _TOKEN_MAILS[mail.purpose]
    context = {
        "username": mail.username,
        "token": mail.token,
        spec.url_variable: token_link(get_settings(), mail.purpose, mail.token),
    }
    await _send(log, mail.recipient, spec.subject, spec.template_name, context)


async def send_account_locked_notice(db: AsyncSession, user_id: str) -> None:
    """Mail the lock notice unless the throttle or the account state forbids it."""
    log = logger.bind(user_id=user_id, purpose="account_locked")
    if get_mailer() is None:
        log.warning("email.not_sent", reason="mail_not_configured")
        return

    notice = await prepare_account_locked_notice(db, uuid.UUID(user_id))
    if notice is None:
        return

    context = {
        "username": notice.username,
        "locked_until": lock_end_text(notice.locked_until, datetime.now(UTC)),
        "frontend_url": get_settings().FRONTEND_URL,
    }
    if await _send(
        log, notice.recipient, ACCOUNT_LOCKED_SUBJECT, "account_locked.html", context
    ):
        await record_account_locked_notice(db, notice)


async def send_email_change_notice(
    db: AsyncSession, token_id: str, *, completed: bool
) -> None:
    """Send the requested or the completed notice of one email change."""
    if completed:
        purpose, subject, template_name = (
            "email_change_completed",
            EMAIL_CHANGE_COMPLETED_SUBJECT,
            "email_change_completed.html",
        )
    else:
        purpose, subject, template_name = (
            "email_change_requested",
            EMAIL_CHANGE_REQUESTED_SUBJECT,
            "email_change_requested.html",
        )
    log = logger.bind(token_id=token_id, purpose=purpose)
    if get_mailer() is None:
        log.warning("email.not_sent", reason="mail_not_configured")
        return

    notice = await prepare_email_change_notice(
        db, uuid.UUID(token_id), completed=completed
    )
    if notice is None:
        return

    log = log.bind(user_id=str(notice.user_id))
    context = {
        "username": notice.username,
        "frontend_url": get_settings().FRONTEND_URL,
    }
    await _send(log, notice.recipient, subject, template_name, context)


async def send_security_notice(db: AsyncSession, user_id: str, purpose: str) -> None:
    """Send one notice about MFA to the account's verified address."""
    log = logger.bind(user_id=user_id, purpose=purpose)
    if get_mailer() is None:
        log.warning("email.not_sent", reason="mail_not_configured")
        return
    notice = await prepare_security_notice(db, uuid.UUID(user_id), purpose)
    if notice is None:
        return
    spec = _SECURITY_MAILS[purpose]
    context = {
        "username": notice.username,
        "frontend_url": get_settings().FRONTEND_URL,
    }
    await _send(log, notice.recipient, spec.subject, spec.template_name, context)
