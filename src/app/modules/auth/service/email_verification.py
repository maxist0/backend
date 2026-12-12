"""Email verification by token, and resending the verification mail."""

import uuid

from fastapi import Request
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import constraint_name, get_logger, hash_token, hit, publish
from app.modules.auth.errors import EmailAlreadyVerifiedError, TokenInvalidError
from app.modules.auth.service._shared import (
    EMAIL_CHANGE_COMPLETED,
    AuditEventType,
    audit,
    publish_token_email,
    refuse_email_token,
)
from app.modules.users import User
from app.modules.users import crud as users_crud
from app.modules.users.errors import EmailTakenError
from app.modules.users.models import EMAIL_UNIQUE_CONSTRAINT, EmailTokenPurpose
from app.modules.users.service import EMAIL_TOKEN_LIFETIME, open_email_token

logger = get_logger(__name__)

# Purposes `POST /auth/email/verify` redeems.
_VERIFY_PURPOSES = (EmailTokenPurpose.VERIFY_EMAIL, EmailTokenPurpose.CHANGE_EMAIL)


async def verify_email(
    db: AsyncSession,
    raw_token: str,
    request: Request | None = None,
) -> None:
    """Redeem a verification or email-change token; commits with its effect.

    A token of an inactive or admin-locked account is refused and closed; see
    `documentation/authentication.md#pending-email-tokens`.

    Raises:
        TokenInvalidError: The token is unknown, a reset token, or no longer
            valid, or its account is inactive or admin-locked.
        TokenExpiredError: The token has expired.
        TokenUsedError: The token was redeemed already.
        EmailTakenError: Another account took the new address meanwhile.
    """
    token_hash = hash_token(raw_token)
    consumed = await users_crud.consume_email_token(db, token_hash, *_VERIFY_PURPOSES)
    if consumed is None:
        refuse_email_token(
            await users_crud.get_email_token_state(db, token_hash), *_VERIFY_PURPOSES
        )
    user_id, purpose = consumed.user_id, consumed.purpose
    # Parallel requests can leave a second open token of this purpose.
    await users_crud.invalidate_tokens_for_user_purpose(db, user_id, purpose)

    user = await users_crud.get_user_by_id(db, user_id)
    if user is None:
        await db.rollback()
        raise TokenInvalidError
    if not user.is_active or user.is_admin_locked():
        # Closed, not redeemed: `token_used` on a retry would reveal the block.
        await db.rollback()
        await users_crud.invalidate_tokens_for_user_purpose(db, user_id, purpose)
        await db.commit()
        logger.warning(
            "auth.email_token_refused", user_id=str(user_id), reason="account_blocked"
        )
        raise TokenInvalidError

    if purpose is EmailTokenPurpose.CHANGE_EMAIL:
        if not consumed.new_email:
            await db.rollback()
            raise TokenInvalidError
        await _apply_email_change(
            db, user, consumed.token_id, consumed.new_email, request
        )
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

    The unique constraint decides a race for the address; a conflict rolls
    everything back. See `documentation/authentication.md#emails`.
    """
    existing = await users_crud.get_user_by_email(db, new_email)
    if existing is not None and existing.id != user.id:
        await db.rollback()
        raise EmailTakenError

    # email_tokens before users (lock order).
    await users_crud.invalidate_tokens_for_user_purpose(
        db, user.id, EmailTokenPurpose.RESET_PASSWORD
    )
    if user.is_email_verified:
        await users_crud.set_email_token_previous_email(db, token_id, user.email)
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
        raise EmailTakenError from None
    await audit(db, AuditEventType.EMAIL_CHANGED, user.id, request)
    await publish(db, EMAIL_CHANGE_COMPLETED, token_id=str(token_id))
    await db.commit()
    logger.info("auth.email_changed", user_id=str(user.id))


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
        raise EmailAlreadyVerifiedError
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
        {"purpose": EmailTokenPurpose.VERIFY_EMAIL.value},
    )
    await publish_token_email(db, token_id)
    await db.commit()
    logger.info("auth.verification_email_resent", user_id=str(user.id))
