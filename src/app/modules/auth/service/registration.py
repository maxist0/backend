"""Registration of a new account, with its verification email."""

from fastapi import Request
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import constraint_name, get_logger, hash_password
from app.modules.auth import crud
from app.modules.auth.errors import UserExistsError
from app.modules.auth.models import (
    AuditEventType,
    EmailTokenPurpose,
    PasswordCredential,
)
from app.modules.auth.service._shared import (
    EMAIL_TOKEN_LIFETIME,
    VERIFICATION_REQUESTED,
    audit,
    enqueue_token_email,
    open_email_token,
)
from app.modules.users import User
from app.modules.users import crud as users_crud
from app.modules.users.models import EMAIL_UNIQUE_CONSTRAINT, USERNAME_UNIQUE_INDEX

logger = get_logger(__name__)

# Unique constraints of `users` -> the 409 message of the pre-check.
_REGISTER_CONFLICT_MESSAGES = {
    USERNAME_UNIQUE_INDEX: "Username already taken",
    EMAIL_UNIQUE_CONSTRAINT: "Email already registered",
}


async def register_user(
    db: AsyncSession,
    username: str,
    email: str,
    password: str,
    display_name: str | None = None,
    request: Request | None = None,
) -> User:
    """Register a new user and send the verification email.

    The pre-checks answer the common case cheaply; the unique constraints
    decide parallel registrations (the loser gets the same 409). The user,
    its password credential, the verification token and the audit rows
    commit together or not at all.

    Returns:
        The new user.

    Raises:
        UserExistsError: The username or the email is already registered.
    """
    if await users_crud.get_user_by_username(db, username):
        raise UserExistsError("Username already taken")
    if await users_crud.get_user_by_email(db, email):
        raise UserExistsError("Email already registered")

    password_hash = await hash_password(password)

    user = User(
        username=username,
        email=email,
        display_name=display_name,
        is_email_verified=False,
    )
    try:
        await users_crud.create_user(db, user)
    except IntegrityError as exc:
        await db.rollback()
        constraint = constraint_name(exc)
        message = _REGISTER_CONFLICT_MESSAGES.get(constraint or "")
        if message is None:
            raise
        # Constraint name only: the error text contains the email/username.
        logger.info("auth.register_conflict", constraint=constraint)
        raise UserExistsError(message) from None

    credential = PasswordCredential(
        user_id=user.id,
        password_hash=password_hash,
    )
    await crud.create_password_credential(db, credential)

    token_id = await open_email_token(
        db, user.id, EmailTokenPurpose.VERIFY_EMAIL, EMAIL_TOKEN_LIFETIME
    )
    await audit(db, AuditEventType.REGISTER, user.id, request)
    await audit(
        db,
        AuditEventType.EMAIL_VERIFICATION_SENT,
        user.id,
        request,
        VERIFICATION_REQUESTED,
    )
    await db.commit()
    await enqueue_token_email(token_id, user.id, EmailTokenPurpose.VERIFY_EMAIL)

    logger.info("auth.user_registered", user_id=str(user.id))
    return user
