"""Email change of a signed-in user, and verification by a redeemed invitation."""

import uuid

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import get_logger, hit, publish
from app.modules.users import crud
from app.modules.users.errors import (
    EmailTakenError,
    EmailUnchangedError,
    WrongPasswordError,
)
from app.modules.users.models import EmailTokenPurpose, User
from app.modules.users.service._shared import (
    EMAIL_CHANGE_REQUESTED,
    EMAIL_TOKEN_LIFETIME,
    AuditEventType,
    audit,
    open_email_token,
    publish_token_email,
)
from app.modules.users.service.credentials import confirm_password

logger = get_logger(__name__)


async def request_email_change(
    db: AsyncSession,
    user: User,
    current_password: str,
    new_email: str,
    request: Request | None = None,
) -> None:
    """Start an email change: mail a confirmation link to the new address.

    The password is checked first, so only the account holder learns whether
    an address is registered.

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
        raise EmailUnchangedError
    # Per recipient against mail bombing; before the lookup, so a 429 does
    # not tell whether the address is registered.
    await hit("users.email_change.new_email", "3/hour", key=new_email)
    if await crud.get_user_by_email(db, new_email) is not None:
        raise EmailTakenError

    token_id = await open_email_token(
        db,
        user_id,
        EmailTokenPurpose.CHANGE_EMAIL,
        EMAIL_TOKEN_LIFETIME,
        new_email=new_email,
    )
    # A reset or change since the confirmation ends this request; see
    # `documentation/authentication.md#pending-email-tokens`.
    current = await crud.lock_and_get_user(db, user_id)
    if current is None or current.password_changed_at != seen:
        await db.rollback()
        await audit(
            db,
            AuditEventType.LOGIN_FAILED,
            user_id,
            request,
            {
                "context": "password_confirmation",
                "reason": "password_changed_meanwhile",
            },
        )
        await db.commit()
        logger.warning("auth.email_change_credentials_changed", user_id=str(user_id))
        raise WrongPasswordError
    await audit(db, AuditEventType.EMAIL_CHANGE_REQUESTED, user_id, request)
    await publish_token_email(db, token_id)
    await publish(db, EMAIL_CHANGE_REQUESTED, token_id=str(token_id))
    await db.commit()
    logger.info("auth.email_change_requested", user_id=str(user_id))


async def verify_email_by_invitation(
    db: AsyncSession, user_id: uuid.UUID, email: str, *, ip_address: str | None
) -> bool:
    """Mark the address verified: an invitation mailed to it was redeemed; no commit.

    The invitation token proves control of the mailbox like a verification
    link does. Only an unverified account whose address is still `email`
    changes; its open verification links are closed. The caller holds no
    lock of a table after `email_tokens` in the lock order.

    Args:
        db: The caller's session; the caller commits.
        user_id: The account that redeemed the invitation.
        email: The invitation's address, lower case.
        ip_address: Client IP, for the audit event.

    Returns:
        True if the address was verified now.
    """
    user = await crud.get_user_by_id(db, user_id)
    if user is None or user.is_email_verified or user.email != email:
        return False
    # email_tokens before users (lock order).
    await crud.invalidate_tokens_for_user_purpose(
        db, user_id, EmailTokenPurpose.VERIFY_EMAIL
    )
    user = await crud.lock_and_get_user(db, user_id)
    if user is None or user.is_email_verified or user.email != email:
        return False
    user.is_email_verified = True
    await crud.update_user(db, user)
    await audit(
        db,
        AuditEventType.EMAIL_VERIFIED,
        user_id,
        details={"reason": "invitation"},
        ip_address=ip_address,
    )
    logger.info("users.email_verified", user_id=str(user_id), reason="invitation")
    return True
