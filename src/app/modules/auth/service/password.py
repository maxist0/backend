"""Password reset by email token and password change of a signed-in user."""

import uuid
from datetime import timedelta

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import (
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
from app.modules.auth.models import AuditEventType, EmailTokenPurpose
from app.modules.auth.service._shared import (
    audit,
    enqueue_token_email,
    open_email_token,
    refuse_email_token,
)
from app.modules.auth.service.login import confirm_password
from app.modules.users import crud as users_crud

logger = get_logger(__name__)

# Validity of the links in the emails, counted from the request. A retried
# or redelivered mail task keeps this expiry, so a late retry sends nothing.
_RESET_TOKEN_LIFETIME = timedelta(hours=1)


async def forgot_password(
    db: AsyncSession,
    email: str,
    request: Request | None = None,
) -> None:
    """Initiate a password reset.

    Always returns normally, so the caller cannot tell whether the address
    belongs to an account. An inactive or admin-locked account gets no
    token and no mail, only an audit row: `verify_email` refuses the
    tokens of such accounts as well. The mail goes to the stored address,
    never to the request input. The response time still differs between
    known and unknown addresses (README, Known issues).

    Raises:
        RateLimitedError: More than 3 requests in an hour for this address,
            counted before the lookup, so the refusal does not tell whether
            the address belongs to an account.
    """
    email = email.lower()
    await hit("auth.password_forgot.email", "3/hour", key=email)
    user = await users_crud.get_user_by_email(db, email)
    if user is None:
        # Nothing to write, but every path commits at the same point: with an
        # Idempotency-Key the commit decides what a parallel retry sees (409
        # or a replay), which must not tell known from unknown addresses.
        await db.commit()
        return

    if not user.is_active or user.is_admin_locked():
        reason = "inactive" if not user.is_active else "locked"
        await audit(
            db,
            AuditEventType.PASSWORD_RESET_REQUESTED,
            user.id,
            request,
            f"No email sent: account {reason}",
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
        "Password reset email requested",
    )
    await db.commit()
    await enqueue_token_email(token_id, user.id, EmailTokenPurpose.RESET_PASSWORD)


async def reset_password(
    db: AsyncSession,
    raw_token: str,
    new_password: str,
    request: Request | None = None,
) -> None:
    """Complete the password-reset flow.

    Revokes every session of the user and every other open email token: a
    pending email change or verification started by whoever knew the old
    password ends here. The redemption, the new hash and the revocations
    commit together, so nothing the old password does meanwhile survives
    the reset, and a failure before the commit changes nothing.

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
    # Ends the read transaction: no transaction stays open over Argon2. A
    # commit, not a rollback: it keeps the request's idempotency key, which
    # a rollback would discard (the reads have nothing else to commit).
    await db.commit()
    new_hash = await hash_password(new_password)
    # Before the redemption, so no row lock lasts over Argon2 and a refusal
    # leaves the token open. The hash read above is still the current
    # password if the redemption succeeds: a change committed after the
    # token was created makes the redemption refuse it. Every valid token
    # runs this verify, so a match takes as long as a mismatch.
    if stored is None:
        await equalize_password_timing(new_password)
    elif await verify_password(new_password, stored[0]):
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
    _token_id, user_id, _purpose, _new_email = consumed
    # Lock order email_tokens -> users -> sessions -> password_credentials.
    await crud.invalidate_open_email_tokens(db, user_id)
    user = await crud.lock_and_get_user(db, user_id)
    if user is None or not user.is_active or user.is_admin_locked():
        # As on `verify_email`: closed, not redeemed, so a lifted block does
        # not revive the link and a retry does not tell that it was blocked.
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
        f"Revoked {revoked} session(s)",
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
    """Change password for an authenticated user.

    Revokes every session except the caller's family (`keep_session_family`,
    the access token's `sid`) and invalidates every open email token
    (reset, verification, pending email change). The current password is
    checked like a login (`confirm_password`).

    Args:
        db: The request's session; the service commits.
        user_id: The signed-in user.
        current_password: Confirms the change like a login.
        new_password: The new password, hashed before any lock is taken.
        keep_session_family: The caller's session family, which survives.
        request: For the audit row's client address and user agent.

    A password change or reset committed after the confirmation wins: the
    request then changes nothing and is refused like a wrong password,
    without counting towards the lockout (the password was right when it
    was checked).

    Raises:
        WrongPasswordError: `current_password` is wrong, the user has no
            password credential, the account is locked, or the password
            changed since it was confirmed.
        PasswordUnchangedError: `new_password` is the current password.
    """
    seen = await confirm_password(
        db, user_id, current_password, request, new_password=new_password
    )

    # Hashed before any lock is taken. The open email tokens, the other
    # sessions and the password change in one commit (lock order
    # email_tokens -> users -> sessions -> password_credentials).
    new_hash = await hash_password(new_password)
    await crud.invalidate_open_email_tokens(db, user_id)
    revoked = await crud.revoke_user_sessions(
        db, user_id, reason="password_changed", except_family=keep_session_family
    )
    # Every password write holds the user lock (taken by the revocation)
    # or, for the rehash, is conditional on the old hash; so once the
    # version is still `seen` here, the hash below cannot overwrite a newer
    # password.
    if not await crud.mark_password_changed_if_unchanged(db, user_id, seen):
        await db.rollback()
        await audit(
            db,
            AuditEventType.LOGIN_FAILED,
            user_id,
            request,
            "Password confirmation, password changed meanwhile",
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
        f"Revoked {revoked} other session(s)",
    )
    await db.commit()

    logger.info("auth.password_changed", user_id=str(user_id), revoked_sessions=revoked)
