"""Email change of a signed-in user; the new address confirms it by its link."""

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
