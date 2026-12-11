"""Password login with lockout, and the password check before account changes.

Steps, commit points and timing: `documentation/authentication.md#password-checks`.
"""

import secrets
import uuid
from datetime import datetime
from typing import NoReturn

from fastapi import Request
from prometheus_client import Counter
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import set_committed_value

from app.core import (
    ActorType,
    AuditValue,
    equalize_password_timing,
    get_logger,
    get_settings,
    hash_password,
    login_admission_limiter,
    password_needs_rehash,
    publish,
    utcnow,
    verify_password,
    wait_like_password_verify,
)
from app.modules.auth import crud
from app.modules.auth.errors import (
    InvalidCredentialsError,
    PasswordUnchangedError,
    WrongPasswordError,
)
from app.modules.auth.schemas import is_username
from app.modules.auth.service._shared import ACCOUNT_LOCKED, AuditEventType, audit
from app.modules.users import User
from app.modules.users import crud as users_crud
from app.modules.users.models import lock_is_active

logger = get_logger(__name__)

LOGIN_FAILURES = Counter(
    "auth_login_failures_total",
    "Refused password logins by reason.",
    ["reason"],
)
LOGIN_FAILURE_REASONS = ("invalid_password", "unknown_user", "locked", "inactive")
for _reason in LOGIN_FAILURE_REASONS:
    # Export every reason from the start, so rate() sees the first failure.
    LOGIN_FAILURES.labels(reason=_reason)
LOCKOUTS = Counter(
    "auth_lockouts_total", "Accounts locked by too many failed password logins."
)
# The count of a failure whose user was deleted meanwhile.
_NOT_COUNTED = crud.FailedLogin(attempts=0, is_locked=False, locked_until=None)


async def authenticate_user(
    db: AsyncSession,
    username: str,
    password: str,
    request: Request | None = None,
) -> User:
    """Verify a password login; lock the account after repeated failures.

    See `documentation/authentication.md#login-steps`.

    Args:
        db: The request's session; committed here.
        username: The submitted name; one outside the username pattern counts
            as unknown.
        password: The submitted password.
        request: For the audit rows' client address and user agent.

    Returns:
        The signed-in user.

    Raises:
        InvalidCredentialsError: Unknown user, wrong password, locked or
            inactive account; one answer for all of them.
    """
    user = await _find_user(db, username, password)
    if user.is_locked:
        await _refuse_or_lift_lock(db, user, request)
    if not user.is_active:
        await _refuse_inactive(user.id, password)
    stored = await _check_password_admitted(db, user.id, password, request)
    await _record_login(db, user, stored, request)
    # After the commit above: its user row lock must not last over Argon2.
    if password_needs_rehash(stored.password_hash):
        await _rehash_password(db, user.id, password, stored.password_hash)
    logger.info("auth.login_success", user_id=str(user.id))
    return user


async def _find_user(db: AsyncSession, username: str, password: str) -> User:
    """Return the user of a login name; refuse an unknown name."""
    # Never looked up outside the pattern: `lower()` in the database could
    # fold it onto another user's ASCII username.
    user = (
        await users_crud.get_user_by_username(db, username)
        if is_username(username)
        else None
    )
    if user is None:
        await equalize_password_timing(password)
        LOGIN_FAILURES.labels(reason="unknown_user").inc()
        logger.warning("auth.login_attempt_unknown_user")
        raise InvalidCredentialsError()
    return user


async def _refuse_or_lift_lock(
    db: AsyncSession, user: User, request: Request | None
) -> None:
    """Refuse an active lock; lift an expired timed lock and commit."""
    if user.is_lock_active():
        await _record_locked_login(db, user.id, user.locked_until, request)
        await _refuse_locked_login()

    # Conditional: a parallel guess may have locked the account again.
    if await crud.clear_expired_lock(db, user.id):
        await audit(
            db,
            AuditEventType.ACCOUNT_UNLOCKED,
            user.id,
            request,
            {"reason": "lock_expired"},
            actor=ActorType.SYSTEM,
        )
        logger.info("auth.account_unlocked", user_id=str(user.id))
    # Before Argon2: the UPDATE holds the user row lock.
    await db.commit()


async def _refuse_inactive(user_id: uuid.UUID, password: str) -> NoReturn:
    """Refuse an inactive account like a wrong password."""
    await equalize_password_timing(password)
    LOGIN_FAILURES.labels(reason="inactive").inc()
    logger.warning("auth.login_attempt_inactive_account", user_id=str(user_id))
    raise InvalidCredentialsError()


async def _check_password_admitted(
    db: AsyncSession, user_id: uuid.UUID, password: str, request: Request | None
) -> crud.StoredPassword:
    """Verify the password under the admission limiter; refuse a lock or a failure."""
    async with login_admission_limiter():
        result = await _check_password(db, user_id, password, request)
    # Outside the limiter: the timing wait must not hold an admission slot.
    if result is None:
        await _refuse_locked_login()
    if isinstance(result, crud.FailedLogin):
        await _refuse_wrong_password(db, user_id, result, request)
    return result


async def _check_password(
    db: AsyncSession, user_id: uuid.UUID, password: str, request: Request | None
) -> crud.StoredPassword | crud.FailedLogin | None:
    """Re-check the lock, verify the password and count a failure.

    Returns:
        The stored password if it matches, the committed failure if not, or
        None if the account was locked meanwhile (audited).
    """
    # Fresh read after the wait: queued guesses may have locked the account.
    lock = await crud.get_lock_state(db, user_id)
    if lock is None:
        LOGIN_FAILURES.labels(reason="unknown_user").inc()
        raise InvalidCredentialsError()
    if lock_is_active(lock.is_locked, lock.locked_until):
        await _record_locked_login(db, user_id, lock.locked_until, request)
        return None

    stored = await _verified_password(db, user_id, password)
    if stored is not None:
        return stored
    settings = get_settings()
    failure = (
        await crud.register_failed_login(
            db, user_id, settings.LOGIN_MAX_ATTEMPTS, settings.LOGIN_LOCKOUT_SECONDS
        )
        or _NOT_COUNTED
    )
    # Before the admission slot is released, so queued guesses see the lock.
    await db.commit()
    return failure


async def _verified_password(
    db: AsyncSession, user_id: uuid.UUID, password: str
) -> crud.StoredPassword | None:
    """Return the stored password if `password` matches it, else None."""
    stored = await crud.get_password_version(db, user_id)
    if stored is None:
        await equalize_password_timing(password)
        return None
    if not await verify_password(password, stored.password_hash):
        return None
    return stored


async def _refuse_wrong_password(
    db: AsyncSession,
    user_id: uuid.UUID,
    failure: crud.FailedLogin,
    request: Request | None,
) -> NoReturn:
    """Count, audit and refuse a wrong login password; record a new lock."""
    LOGIN_FAILURES.labels(reason="invalid_password").inc()
    logger.warning("auth.login_failed", user_id=str(user_id), attempts=failure.attempts)
    await _record_failure(
        db, user_id, failure, request, actor=ActorType.ANONYMOUS, context="login"
    )
    raise InvalidCredentialsError()


async def _record_login(
    db: AsyncSession,
    user: User,
    stored: crud.StoredPassword,
    request: Request | None,
) -> None:
    """Reset the counters unless locked or the password changed; commit."""
    last_login_at = await crud.record_successful_login(db, user.id, stored.changed_at)
    if last_login_at is None:
        # No timing wait: this request ran a real verify already.
        lock = await crud.get_lock_state(db, user.id)
        if lock is None or lock_is_active(lock.is_locked, lock.locked_until):
            await _record_locked_login(
                db, user.id, lock.locked_until if lock else None, request
            )
        else:
            await _record_outdated_password_login(db, user.id, request)
        raise InvalidCredentialsError()
    # Not marked dirty, so a later flush cannot write these values again.
    set_committed_value(user, "failed_login_attempts", 0)
    set_committed_value(user, "is_locked", False)
    set_committed_value(user, "locked_until", None)
    set_committed_value(user, "last_login_at", last_login_at)
    await audit(db, AuditEventType.LOGIN_SUCCESS, user.id, request)
    await db.commit()


async def _record_failure(
    db: AsyncSession,
    user_id: uuid.UUID,
    failure: crud.FailedLogin,
    request: Request | None,
    *,
    actor: ActorType,
    context: str,
) -> None:
    """Audit and commit a wrong password, or the lock it set.

    `context` names the check: `login` or `password_confirmation`.
    """
    details: dict[str, AuditValue] = {"context": context, "attempts": failure.attempts}
    # Exactly one request reaches the threshold; it records the lock.
    if failure.is_locked and failure.attempts == get_settings().LOGIN_MAX_ATTEMPTS:
        LOCKOUTS.inc()
        await audit(
            db,
            AuditEventType.ACCOUNT_LOCKED,
            user_id,
            request,
            {**details, "reason": "failed_attempts"},
            actor=actor,
        )
        await publish(db, ACCOUNT_LOCKED, user_id=str(user_id))
        await db.commit()
        logger.warning(
            "auth.account_locked", user_id=str(user_id), attempts=failure.attempts
        )
    else:
        await audit(
            db,
            AuditEventType.LOGIN_FAILED,
            user_id,
            request,
            {**details, "reason": "wrong_password"},
            actor=actor,
        )
        await db.commit()


async def _record_locked_login(
    db: AsyncSession,
    user_id: uuid.UUID,
    locked_until: datetime | None,
    request: Request | None,
) -> None:
    """Audit, log and count a login on a locked account; commits the audit row."""
    LOGIN_FAILURES.labels(reason="locked").inc()
    remaining = (
        max(int((locked_until - utcnow()).total_seconds()), 0)
        if locked_until is not None
        else None
    )
    await audit(
        db,
        AuditEventType.LOGIN_FAILED,
        user_id,
        request,
        {
            "context": "login",
            "reason": "account_locked",
            "remaining_seconds": remaining,
        },
        actor=ActorType.ANONYMOUS,
    )
    await db.commit()
    logger.warning(
        "auth.login_attempt_locked_account",
        user_id=str(user_id),
        remaining_seconds=remaining,
    )


async def _refuse_locked_login() -> NoReturn:
    """Refuse a locked account like a wrong password, without running Argon2."""
    await wait_like_password_verify()
    raise InvalidCredentialsError()


async def _record_outdated_password_login(
    db: AsyncSession, user_id: uuid.UUID, request: Request | None
) -> None:
    """Audit a login whose password changed while it was checked.

    Not a failed attempt: the password was right when it was read.
    """
    LOGIN_FAILURES.labels(reason="invalid_password").inc()
    await audit(
        db,
        AuditEventType.LOGIN_FAILED,
        user_id,
        request,
        {"context": "login", "reason": "password_changed_meanwhile"},
        actor=ActorType.ANONYMOUS,
    )
    await db.commit()
    logger.warning("auth.login_credentials_changed", user_id=str(user_id))


async def _rehash_password(
    db: AsyncSession, user_id: uuid.UUID, password: str, old_hash: str
) -> None:
    """Store `password` with the current Argon2 parameters; best effort."""
    try:
        new_hash = await hash_password(password)
        # A savepoint: rolling back the session would expire the returned User.
        async with db.begin_nested():
            rehashed = await crud.update_password_hash(
                db, user_id, new_hash, expected_hash=old_hash
            )
    except Exception as exc:  # noqa: BLE001 - a failed rehash never fails the login
        logger.warning(
            "auth.password_rehash_failed",
            user_id=str(user_id),
            error_type=type(exc).__name__,
        )
        return
    await db.commit()
    if rehashed:
        logger.info("auth.password_rehashed", user_id=str(user_id))


async def confirm_password(
    db: AsyncSession,
    user_id: uuid.UUID,
    password: str,
    request: Request | None,
    *,
    new_password: str | None = None,
) -> datetime | None:
    """Check the current password of a signed-in user like a login attempt.

    Commits its writes, a refusal included. See
    `documentation/authentication.md#password-confirmation`.

    Args:
        db: The request's session; committed here.
        user_id: The signed-in user.
        password: The current password to confirm.
        request: For the audit rows' client address and user agent.
        new_password: For a password change: refused if it equals
            `password`, once that is verified.

    Returns:
        The credential version (`users.password_changed_at`) read together
        with the verified hash, for a write that must not overwrite a newer
        password.

    Raises:
        WrongPasswordError: The password is wrong, the user has no password
            credential, or the account is locked.
        PasswordUnchangedError: `new_password` equals the verified current
            password.
    """
    lock = await crud.get_lock_state(db, user_id)
    if lock is None or lock_is_active(lock.is_locked, lock.locked_until):
        await _audit_locked_confirmation(db, user_id, request)
        await wait_like_password_verify()
        raise WrongPasswordError()

    stored = await _verified_password(db, user_id, password)
    if stored is None:
        await _refuse_wrong_confirmation(db, user_id, request)

    if new_password is not None and secrets.compare_digest(
        new_password.encode(), password.encode()
    ):
        # Before any write: the refusal keeps no idempotency key.
        logger.info("auth.password_change_unchanged", user_id=str(user_id))
        raise PasswordUnchangedError()

    # A lock committed by a parallel wrong guess meanwhile still wins.
    if not await crud.reset_failed_logins(db, user_id):
        await _audit_locked_confirmation(db, user_id, request)
        raise WrongPasswordError()
    # Releases the user row lock before the caller hashes or locks email_tokens.
    await db.commit()
    return stored.changed_at


async def _audit_locked_confirmation(
    db: AsyncSession, user_id: uuid.UUID, request: Request | None
) -> None:
    """Audit and commit a password confirmation on a locked account."""
    await audit(
        db,
        AuditEventType.LOGIN_FAILED,
        user_id,
        request,
        {"context": "password_confirmation", "reason": "account_locked"},
    )
    await db.commit()


async def _refuse_wrong_confirmation(
    db: AsyncSession, user_id: uuid.UUID, request: Request | None
) -> NoReturn:
    """Count, audit and refuse a wrong current password; record a new lock."""
    settings = get_settings()
    failure = (
        await crud.register_failed_login(
            db, user_id, settings.LOGIN_MAX_ATTEMPTS, settings.LOGIN_LOCKOUT_SECONDS
        )
        or _NOT_COUNTED
    )
    logger.warning(
        "auth.password_confirmation_failed",
        user_id=str(user_id),
        attempts=failure.attempts,
    )
    await _record_failure(
        db,
        user_id,
        failure,
        request,
        actor=ActorType.USER,
        context="password_confirmation",
    )
    raise WrongPasswordError()
