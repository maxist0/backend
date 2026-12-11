"""What the mail tasks read in the worker before they send."""

import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from app.core import ActorType, get_logger, hash_token, utcnow
from app.modules.auth import crud
from app.modules.auth.models import EmailTokenPurpose
from app.modules.auth.service._shared import AuditEventType, audit
from app.modules.users import crud as users_crud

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
    user = await users_crud.get_user_by_id(db, token.user_id) if token else None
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
    user = await users_crud.get_user_by_id(db, user_id)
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
    user = await users_crud.get_user_by_id(db, token.user_id) if token else None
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
