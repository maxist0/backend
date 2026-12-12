"""Password change of a signed-in user."""

import uuid

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import get_logger, hash_password
from app.modules.users import crud
from app.modules.users.errors import WrongPasswordError
from app.modules.users.service._shared import AuditEventType, audit
from app.modules.users.service.credentials import confirm_password

logger = get_logger(__name__)


async def change_password(
    db: AsyncSession,
    user_id: uuid.UUID,
    current_password: str,
    new_password: str,
    keep_session_family: uuid.UUID,
    request: Request | None = None,
) -> None:
    """Change the password of a signed-in user after `confirm_password`.

    Revokes every session except the caller's family and invalidates every
    open email token. A password change or reset committed after the
    confirmation wins; see `documentation/authentication.md#serialisation`.

    Args:
        db: The request's session; the service commits.
        user_id: The signed-in user.
        current_password: Confirms the change like a login.
        new_password: The new password, hashed before any lock is taken.
        keep_session_family: The caller's session family, which survives.
        request: For the audit row's client address and user agent.

    Raises:
        WrongPasswordError: `current_password` is wrong, the user has no
            password credential, the account is locked, or the password
            changed since it was confirmed.
        PasswordUnchangedError: `new_password` is the current password.
    """
    seen = await confirm_password(
        db, user_id, current_password, request, new_password=new_password
    )

    # Hashed before any lock; lock order email_tokens -> users -> sessions
    # -> password_credentials.
    new_hash = await hash_password(new_password)
    await crud.invalidate_open_email_tokens(db, user_id)
    revoked = await crud.revoke_user_sessions(
        db, user_id, reason="password_changed", except_family=keep_session_family
    )
    # Under the user lock (taken by the revocation): a version still `seen`
    # means no newer password exists.
    if not await crud.mark_password_changed_if_unchanged(db, user_id, seen):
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
        logger.warning("auth.password_change_credentials_changed", user_id=str(user_id))
        raise WrongPasswordError
    await crud.update_password_hash(db, user_id, new_hash)
    await audit(
        db,
        AuditEventType.PASSWORD_CHANGED,
        user_id,
        request,
        {"revoked_sessions": revoked},
    )
    await db.commit()

    logger.info("auth.password_changed", user_id=str(user_id), revoked_sessions=revoked)
