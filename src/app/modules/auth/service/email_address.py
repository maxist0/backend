"""Email verification, its resending, and the email change."""

import uuid

from fastapi import Request
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import constraint_name, get_logger, hash_token, hit
from app.modules.auth import crud
from app.modules.auth.errors import (
    EmailAlreadyVerifiedError,
    EmailTakenError,
    EmailUnchangedError,
    TokenInvalidError,
    WrongPasswordError,
)
from app.modules.auth.models import AuditEventType, EmailTokenPurpose
from app.modules.auth.service._shared import (
    EMAIL_TOKEN_LIFETIME,
    VERIFICATION_REQUESTED,
    audit,
    enqueue_email,
    enqueue_token_email,
    open_email_token,
    refuse_email_token,
)
from app.modules.auth.service.login import confirm_password
from app.modules.auth.tasks import (
    send_email_change_completed_notice_task,
    send_email_change_requested_notice_task,
)
from app.modules.users import User
from app.modules.users import crud as users_crud
from app.modules.users.models import EMAIL_UNIQUE_CONSTRAINT

logger = get_logger(__name__)

# Purposes `POST /auth/email/verify` redeems.
_VERIFY_PURPOSES = (EmailTokenPurpose.VERIFY_EMAIL, EmailTokenPurpose.CHANGE_EMAIL)


async def verify_email(
    db: AsyncSession,
    raw_token: str,
    request: Request | None = None,
) -> None:
    """Redeem a verification or email-change token.

    A verification token marks the address verified. An email-change token
    replaces the address with the confirmed new one, which this step also
    verifies. The redemption commits together with its effect.

    A token of an inactive or admin-locked account is refused like an
    invalid one and closed, so lifting the block later does not revive a
    link that may be in the wrong hands; the user requests a new one.

    Raises:
        TokenInvalidError: The token is unknown, a reset token, or no longer
            valid, or its account is inactive or admin-locked.
        TokenExpiredError: The token has expired.
        TokenUsedError: The token was redeemed already.
        EmailTakenError: Another account took the new address meanwhile.
    """
    token_hash = hash_token(raw_token)
    consumed = await crud.consume_email_token(db, token_hash, *_VERIFY_PURPOSES)
    if consumed is None:
        refuse_email_token(
            await crud.get_email_token_state(db, token_hash), *_VERIFY_PURPOSES
        )
    token_id, user_id, purpose, new_email = consumed
    # Parallel requests can leave a second open token of this purpose; it
    # ends with this redemption (email_tokens first in the lock order).
    await crud.invalidate_tokens_for_user_purpose(db, user_id, purpose)

    user = await users_crud.get_user_by_id(db, user_id)
    if user is None:
        await db.rollback()
        raise TokenInvalidError()
    if not user.is_active or user.is_admin_locked():
        # Closed, not redeemed: a redeemed token would answer a retry as used
        # and so tell that the account is blocked. Closed for good, so lifting
        # the block does not revive a link that may be in the wrong hands.
        await db.rollback()
        await crud.invalidate_tokens_for_user_purpose(db, user_id, purpose)
        await db.commit()
        logger.warning(
            "auth.email_token_refused", user_id=str(user_id), reason="account_blocked"
        )
        raise TokenInvalidError()

    if purpose is EmailTokenPurpose.CHANGE_EMAIL:
        if not new_email:
            await db.rollback()
            raise TokenInvalidError()
        await _apply_email_change(db, user, token_id, new_email, request)
        return

    user.is_email_verified = True
    await users_crud.update_user(db, user)
    await audit(db, AuditEventType.EMAIL_VERIFIED, user.id, request)
    await db.commit()
    logger.info("auth.email_verified", user_id=str(user.id))


async def _apply_email_change(
    db: AsyncSession,
    user: User,
    token_id: uuid.UUID,
    new_email: str,
    request: Request | None,
) -> None:
    """Switch `user` to the confirmed `new_email`; commits the redemption.

    Uniqueness is checked again because the address may have been taken
    since the change was requested; the unique constraint decides a race.
    Reset links mailed to the old address stop working in the same commit.
    If the old address was verified, the token keeps it (`previous_email`)
    for the notice to it, enqueued after the commit; an address nobody
    confirmed gets no mail. A conflict rolls everything back.
    """
    existing = await users_crud.get_user_by_email(db, new_email)
    if existing is not None and existing.id != user.id:
        await db.rollback()
        raise EmailTakenError()

    # email_tokens before users (lock order).
    await crud.invalidate_tokens_for_user_purpose(
        db, user.id, EmailTokenPurpose.RESET_PASSWORD
    )
    if user.is_email_verified:
        await crud.set_email_token_previous_email(db, token_id, user.email)
    user.email = new_email
    user.is_email_verified = True
    try:
        await users_crud.update_user(db, user)
    except IntegrityError as exc:
        await db.rollback()
        constraint = constraint_name(exc)
        if constraint != EMAIL_UNIQUE_CONSTRAINT:
            raise
        # Constraint name only: the error text contains the email.
        logger.info("auth.email_change_conflict", constraint=constraint)
        raise EmailTakenError() from None
    await audit(db, AuditEventType.EMAIL_CHANGED, user.id, request)
    await db.commit()
    logger.info("auth.email_changed", user_id=str(user.id))
    await enqueue_email(
        send_email_change_completed_notice_task.kiq,
        token_id,
        user_id=user.id,
        purpose="email_change_completed",
    )


async def resend_verification_email(
    db: AsyncSession,
    user: User,
    request: Request | None = None,
) -> None:
    """Send a new verification token; older ones stop working.

    Raises:
        EmailAlreadyVerifiedError: The address is verified already.
        RateLimitedError: More than 3 mails in an hour to this address.
    """
    if user.is_email_verified:
        raise EmailAlreadyVerifiedError()
    # Per recipient as well as per user: an address freed by an email
    # change and registered again must not get a fresh allowance.
    await hit("auth.email_verify_resend.email", "3/hour", key=user.email)

    token_id = await open_email_token(
        db, user.id, EmailTokenPurpose.VERIFY_EMAIL, EMAIL_TOKEN_LIFETIME
    )
    await audit(
        db,
        AuditEventType.EMAIL_VERIFICATION_SENT,
        user.id,
        request,
        VERIFICATION_REQUESTED,
    )
    await db.commit()
    await enqueue_token_email(token_id, user.id, EmailTokenPurpose.VERIFY_EMAIL)
    logger.info("auth.verification_email_resent", user_id=str(user.id))


async def request_email_change(
    db: AsyncSession,
    user: User,
    current_password: str,
    new_email: str,
    request: Request | None = None,
) -> None:
    """Start an email change: mail a confirmation link to the new address.

    The account keeps its current address until the link is redeemed
    (`verify_email`); that address gets a notice that a change was
    requested. A new request invalidates the previous link. The
    password is checked first, so only the account holder learns whether an
    address is registered.

    Raises:
        WrongPasswordError: `current_password` is wrong, the user has no
            password credential, or the account is locked.
        EmailUnchangedError: `new_email` is the current address.
        RateLimitedError: More than 3 requests in an hour for `new_email`,
            from all accounts together.
        EmailTakenError: `new_email` belongs to another account.
    """
    user_id = user.id
    seen = await confirm_password(db, user_id, current_password, request)
    if new_email == user.email:
        raise EmailUnchangedError()
    # Per recipient, from all accounts together, against mail bombing; before
    # the lookup, so a 429 does not tell whether the address is registered.
    await hit("auth.email_change.new_email", "3/hour", key=new_email)
    if await users_crud.get_user_by_email(db, new_email) is not None:
        raise EmailTakenError()

    token_id = await open_email_token(
        db,
        user_id,
        EmailTokenPurpose.CHANGE_EMAIL,
        EMAIL_TOKEN_LIFETIME,
        new_email=new_email,
    )
    # A reset or change committed since the confirmation ends this request:
    # it may have invalidated the open tokens before this one existed. The
    # user lock (after email_tokens in the lock order) waits for a reset in
    # flight; a reset that takes it later stamps a `password_changed_at`
    # after this token's `created_at`, which the redemption refuses.
    current = await crud.lock_and_get_user(db, user_id)
    if current is None or current.password_changed_at != seen:
        await db.rollback()
        await audit(
            db,
            AuditEventType.LOGIN_FAILED,
            user_id,
            request,
            "Password confirmation, password changed meanwhile",
        )
        await db.commit()
        logger.warning("auth.email_change_credentials_changed", user_id=str(user_id))
        raise WrongPasswordError()
    await audit(
        db,
        AuditEventType.EMAIL_VERIFICATION_SENT,
        user_id,
        request,
        "Email change requested",
    )
    await db.commit()
    await enqueue_token_email(token_id, user_id, EmailTokenPurpose.CHANGE_EMAIL)
    await enqueue_email(
        send_email_change_requested_notice_task.kiq,
        token_id,
        user_id=user_id,
        purpose="email_change_requested",
    )
    logger.info("auth.email_change_requested", user_id=str(user_id))
