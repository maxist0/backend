"""Password reset by email token and password change of a signed-in user."""

import uuid
from datetime import timedelta

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import (
    ActorType,
    equalize_password_timing,
    get_logger,
    hash_password,
    hash_token,
    hit,
    verify_password,
)
from app.modules.auth import crud
from app.modules.auth.errors import (
    PasswordUnchangedError,
    TokenInvalidError,
    WrongPasswordError,
)
from app.modules.auth.models import EmailTokenPurpose
from app.modules.auth.service._shared import (
    AuditEventType,
    audit,
    open_email_token,
    publish_token_email,
    refuse_email_token,
)
from app.modules.auth.service.login import confirm_password
from app.modules.users import crud as users_crud

logger = get_logger(__name__)

# Counted from the request; a retried mail task keeps this expiry.
_RESET_TOKEN_LIFETIME = timedelta(hours=1)


async def forgot_password(
    db: AsyncSession,
    email: str,
    request: Request | None = None,
) -> None:
    """Start a password reset; answers alike whether the address is known.

    An inactive or admin-locked account gets no token and no mail, only an
    audit row. See `documentation/authentication.md#pending-email-tokens`.

    Raises:
        RateLimitedError: More than 3 requests in an hour for this address,
            counted before the lookup.
    """
    email = email.lower()
    await hit("auth.password_forgot.email", "3/hour", key=email)
    user = await users_crud.get_user_by_email(db, email)
    if user is None:
        # Every path commits here: with an Idempotency-Key the commit point
        # must not tell known from unknown addresses.
        await db.commit()
        return

    if not user.is_active or user.is_admin_locked():
        reason = "account_inactive" if not user.is_active else "account_locked"
        await audit(
            db,
            AuditEventType.PASSWORD_RESET_REQUESTED,
            user.id,
            request,
            {"email_sent": False, "reason": reason},
            actor=ActorType.ANONYMOUS,
        )
        await db.commit()
        logger.warning(
            "auth.password_reset_refused_account_blocked", user_id=str(user.id)
        )
        return

    token_id = await open_email_token(
        db, user.id, EmailTokenPurpose.RESET_PASSWORD, _RESET_TOKEN_LIFETIME
    )
    await audit(
        db,
        AuditEventType.PASSWORD_RESET_REQUESTED,
        user.id,
        request,
        {"email_sent": True},
        actor=ActorType.ANONYMOUS,
    )
    await publish_token_email(db, token_id)
    await db.commit()


async def reset_password(
    db: AsyncSession,
    raw_token: str,
    new_password: str,
    request: Request | None = None,
) -> None:
    """Complete a password reset; revoke every session and open email token.

    The redemption, the new hash and the revocations commit together. See
    `documentation/authentication.md#serialisation`.

    Raises:
        TokenInvalidError: The token is unknown, not a reset token, or no
            longer valid, or its account is inactive or admin-locked.
        TokenExpiredError: The token has expired.
        TokenUsedError: The token was redeemed, also while the new
            password was being hashed.
        PasswordUnchangedError: The new password is the current one; the
            token stays open for a corrected attempt.
    """
    token_hash = hash_token(raw_token)
    # Checked before hashing, so an invalid token never costs Argon2.
    state = await crud.get_email_token_state(db, token_hash)
    if (
        state is None
        or state.purpose is not EmailTokenPurpose.RESET_PASSWORD
        or not state.is_open()
    ):
        refuse_email_token(state, EmailTokenPurpose.RESET_PASSWORD)
    stored = await crud.get_password_version(db, state.user_id)
    # No transaction open over Argon2; a rollback would discard the
    # request's idempotency key.
    await db.commit()
    new_hash = await hash_password(new_password)
    # Before the redemption, so no row lock lasts over Argon2 and a refusal
    # leaves the token open.
    if stored is None:
        await equalize_password_timing(new_password)
    elif await verify_password(new_password, stored.password_hash):
        logger.info("auth.password_reset_unchanged", user_id=str(state.user_id))
        raise PasswordUnchangedError()

    consumed = await crud.consume_email_token(
        db, token_hash, EmailTokenPurpose.RESET_PASSWORD
    )
    if consumed is None:
        refuse_email_token(
            await crud.get_email_token_state(db, token_hash),
            EmailTokenPurpose.RESET_PASSWORD,
        )
    user_id = consumed.user_id
    # Lock order email_tokens -> users -> sessions -> password_credentials.
    await crud.invalidate_open_email_tokens(db, user_id)
    user = await crud.lock_and_get_user(db, user_id)
    if user is None or not user.is_active or user.is_admin_locked():
        # Closed, not redeemed, as on `verify_email`.
        await db.rollback()
        await crud.invalidate_tokens_for_user_purpose(
            db, user_id, EmailTokenPurpose.RESET_PASSWORD
        )
        await db.commit()
        logger.warning(
            "auth.email_token_refused", user_id=str(user_id), reason="account_blocked"
        )
        raise TokenInvalidError()
    revoked = await crud.revoke_user_sessions(db, user_id, reason="password_reset")
    await crud.mark_password_changed(db, user_id)
    await crud.update_password_hash(db, user_id, new_hash)
    await audit(
        db,
        AuditEventType.PASSWORD_RESET_COMPLETED,
        user_id,
        request,
        {"revoked_sessions": revoked},
    )
    await db.commit()
    logger.info(
        "auth.password_reset_completed",
        user_id=str(user_id),
        revoked_sessions=revoked,
    )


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
        raise WrongPasswordError()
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
