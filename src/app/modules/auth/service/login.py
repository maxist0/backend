"""Password login with lockout, and the password check before account changes."""

import secrets
import uuid
from datetime import datetime
from typing import NoReturn

from fastapi import Request
from prometheus_client import Counter
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import set_committed_value

from app.core import (
    equalize_password_timing,
    get_logger,
    get_settings,
    hash_password,
    login_admission_limiter,
    password_needs_rehash,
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
from app.modules.auth.models import AuditEventType
from app.modules.auth.schemas import is_username
from app.modules.auth.service._shared import audit, enqueue_email
from app.modules.auth.tasks import send_account_locked_notice_task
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


async def _record_lockout(
    db: AsyncSession,
    user_id: uuid.UUID,
    attempts: int,
    request: Request | None,
    detail: str,
) -> None:
    """Audit, log and count a lock set by failed passwords; notify the user.

    Called by the one request whose failure reached `LOGIN_MAX_ATTEMPTS`.
    Commits the caller's transaction with the audit row before the notice
    is enqueued, and the caller answers the same way whether the enqueue
    worked or not.
    """
    LOCKOUTS.inc()
    await audit(db, AuditEventType.ACCOUNT_LOCKED, user_id, request, detail)
    await db.commit()
    logger.warning("auth.account_locked", user_id=str(user_id), attempts=attempts)
    await enqueue_email(
        send_account_locked_notice_task.kiq,
        user_id,
        user_id=user_id,
        purpose="account_locked",
    )


async def _record_locked_login(
    db: AsyncSession,
    user_id: uuid.UUID,
    locked_until: datetime | None,
    request: Request | None,
) -> None:
    """Audit, log and count a login attempt on a locked account.

    Commits the audit row: the caller raises the refusal next, which would
    roll it back.
    """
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
        "Account locked"
        if remaining is None
        else f"Account locked, {remaining}s remaining",
    )
    await db.commit()
    logger.warning(
        "auth.login_attempt_locked_account",
        user_id=str(user_id),
        remaining_seconds=remaining,
    )


async def _refuse_locked_login() -> NoReturn:
    """Refuse a guess on a locked account like a wrong password.

    Same answer and, without running Argon2, about the same duration, so
    neither reveals that the account exists or is locked.
    """
    await wait_like_password_verify()
    raise InvalidCredentialsError()


async def authenticate_user(  # noqa: PLR0912, PLR0915 - the lock checks, their order and the timing equalisation stay reviewable in one place
    db: AsyncSession,
    username: str,
    password: str,
    request: Request | None = None,
) -> User:
    """Verify credentials. Handles account locking on repeated failures.

    Every refusal (unknown user, wrong password, locked or inactive account)
    raises the same `InvalidCredentialsError`. A name that is not a
    well-formed username counts as unknown.

    Burst safety: the credential check runs under an admission limiter, it
    re-reads the lock state after the wait, and a failure is counted before
    the slot is released. Once one guess of a burst has locked the account,
    later guesses are refused without an Argon2 evaluation. The success
    path is a conditional UPDATE that refuses if a lock, or a password
    change or reset, was committed while the password was being verified.
    """
    settings = get_settings()
    # A name outside the pattern is never looked up: `lower()` in the
    # database could fold it onto another user's ASCII username.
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

    # Locked account: is_locked with locked_until NULL is indefinite (admin),
    # a timed lock ends once locked_until lies in the past.
    if user.is_locked:
        if user.is_lock_active():
            await _record_locked_login(db, user.id, user.locked_until, request)
            await _refuse_locked_login()

        # The timed lock has expired: clear it, unless a parallel guess
        # locked the account again since the check above.
        if await crud.clear_expired_lock(db, user.id):
            await audit(
                db,
                AuditEventType.ACCOUNT_UNLOCKED,
                user.id,
                request,
                "Lock expired",
            )
            logger.info("auth.account_unlocked", user_id=str(user.id))
        # Commit before the password check: the UPDATE holds the user row
        # lock, which must not last over Argon2, and the cleared lock stays
        # cleared whatever this attempt's outcome.
        await db.commit()

    if not user.is_active:
        await equalize_password_timing(password)
        LOGIN_FAILURES.labels(reason="inactive").inc()
        logger.warning("auth.login_attempt_inactive_account", user_id=str(user.id))
        raise InvalidCredentialsError()

    locked_meanwhile = False
    stored: tuple[str, datetime | None] | None = None
    failure: tuple[int, bool, datetime | None] | None = None
    async with login_admission_limiter():
        # Re-check after the wait: guesses evaluated meanwhile may have
        # locked the account (fresh read, not the cached User).
        lock_state = await crud.get_lock_state(db, user.id)
        if lock_state is None:
            LOGIN_FAILURES.labels(reason="unknown_user").inc()
            raise InvalidCredentialsError()
        if lock_is_active(*lock_state):
            await _record_locked_login(db, user.id, lock_state[1], request)
            locked_meanwhile = True
        else:
            # The hash and its version in one read: the success write below
            # is conditional on that version.
            stored = await crud.get_password_version(db, user.id)
            if stored is None:
                await equalize_password_timing(password)
                valid = False
            else:
                valid = await verify_password(password, stored[0])

            if not valid:
                # Atomic increment + lock in the database (no lost update),
                # committed before the admission slot is released, so the
                # guesses queued behind this one see the lock.
                failure = await crud.register_failed_login(
                    db,
                    user.id,
                    settings.LOGIN_MAX_ATTEMPTS,
                    settings.LOGIN_LOCKOUT_SECONDS,
                ) or (0, False, None)
                await db.commit()

    if locked_meanwhile:
        # Outside the limiter: the timing wait must not hold an admission slot.
        await _refuse_locked_login()

    if failure is not None or stored is None:
        attempts, is_locked, _locked_until = failure or (0, False, None)
        LOGIN_FAILURES.labels(reason="invalid_password").inc()
        logger.warning("auth.login_failed", user_id=str(user.id), attempts=attempts)
        # Exactly one request reaches the threshold; it records the lock.
        if is_locked and attempts == settings.LOGIN_MAX_ATTEMPTS:
            await _record_lockout(
                db,
                user.id,
                attempts,
                request,
                f"Locked after {attempts} failed attempts",
            )
        else:
            await audit(db, AuditEventType.LOGIN_FAILED, user.id, request)
            await db.commit()
        raise InvalidCredentialsError()

    # Success: reset the counters, unless a parallel guess locked the account
    # or the password changed while it was being verified (conditional
    # UPDATE). No timing wait on a refusal: this request has already run a
    # real verify, so it already takes as long as a wrong password.
    password_hash, password_changed_at = stored
    last_login_at = await crud.record_successful_login(db, user.id, password_changed_at)
    if last_login_at is None:
        lock_state = await crud.get_lock_state(db, user.id)
        if lock_state is None or lock_is_active(*lock_state):
            await _record_locked_login(
                db, user.id, lock_state[1] if lock_state else None, request
            )
        else:
            await _record_outdated_password_login(db, user.id, request)
        raise InvalidCredentialsError()
    # Mirror the written row into the cached object without marking it
    # dirty, so a later flush cannot write these values a second time.
    set_committed_value(user, "failed_login_attempts", 0)
    set_committed_value(user, "is_locked", False)
    set_committed_value(user, "locked_until", None)
    set_committed_value(user, "last_login_at", last_login_at)
    await audit(db, AuditEventType.LOGIN_SUCCESS, user.id, request)
    await db.commit()

    # After the commit: the reset above holds the user row lock until then,
    # and it must not last over the Argon2 hashing.
    if password_needs_rehash(password_hash):
        await _rehash_password(db, user.id, password, password_hash)

    logger.info("auth.login_success", user_id=str(user.id))
    return user


async def _record_outdated_password_login(
    db: AsyncSession, user_id: uuid.UUID, request: Request | None
) -> None:
    """Audit, log and count a login whose password changed while it was checked.

    The password was right when it was read, so the failure counter stays:
    a reset racing the real user's login must not count towards a lockout.
    Commits the audit row before the caller raises the refusal.
    """
    LOGIN_FAILURES.labels(reason="invalid_password").inc()
    await audit(
        db,
        AuditEventType.LOGIN_FAILED,
        user_id,
        request,
        "Password changed during login",
    )
    await db.commit()
    logger.warning("auth.login_credentials_changed", user_id=str(user_id))


async def _rehash_password(
    db: AsyncSession, user_id: uuid.UUID, password: str, old_hash: str
) -> None:
    """Store `password` hashed with the configured Argon2 parameters.

    Best effort: the login has already committed, so a failure keeps the
    old hash and the login goes on. Only `old_hash` is replaced, so a
    password change or reset committed meanwhile is never overwritten.
    The savepoint confines a failed write to itself; rolling back the whole
    session would expire the loaded `User` the login still returns.
    """
    try:
        new_hash = await hash_password(password)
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

    Same counter, threshold and timed lock as `authenticate_user`, and like
    there a lock does not end sessions. While the account is locked even
    the correct password is refused, without an Argon2 evaluation. A
    correct password resets the counter, as a successful login does.

    Commits its writes, a refusal included: a refusal is raised and would
    roll them back, and a success must release the user row lock of the
    reset before the caller hashes a new password or touches `email_tokens`
    (lock order email_tokens -> users).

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
    settings = get_settings()
    lock_state = await crud.get_lock_state(db, user_id)
    if lock_state is None or lock_is_active(*lock_state):
        await audit(
            db,
            AuditEventType.LOGIN_FAILED,
            user_id,
            request,
            "Password confirmation, account locked",
        )
        await db.commit()
        await wait_like_password_verify()
        raise WrongPasswordError()

    stored = await crud.get_password_version(db, user_id)
    if stored is None:
        await equalize_password_timing(password)
        valid = False
    else:
        valid = await verify_password(password, stored[0])

    if stored is None or not valid:
        attempts, is_locked, _locked_until = await crud.register_failed_login(
            db, user_id, settings.LOGIN_MAX_ATTEMPTS, settings.LOGIN_LOCKOUT_SECONDS
        ) or (0, False, None)
        logger.warning(
            "auth.password_confirmation_failed", user_id=str(user_id), attempts=attempts
        )
        # Exactly one request reaches the threshold; it records the lock.
        if is_locked and attempts == settings.LOGIN_MAX_ATTEMPTS:
            await _record_lockout(
                db,
                user_id,
                attempts,
                request,
                f"Locked after {attempts} failed attempts (password confirmation)",
            )
        else:
            await audit(
                db,
                AuditEventType.LOGIN_FAILED,
                user_id,
                request,
                "Password confirmation",
            )
            await db.commit()
        raise WrongPasswordError()

    if new_password is not None and secrets.compare_digest(
        new_password.encode(), password.encode()
    ):
        # Before any write: the refusal commits nothing, so it keeps no
        # idempotency key, and the corrected request runs.
        logger.info("auth.password_change_unchanged", user_id=str(user_id))
        raise PasswordUnchangedError()

    # A lock committed by a parallel wrong guess meanwhile still wins.
    if not await crud.reset_failed_logins(db, user_id):
        await audit(
            db,
            AuditEventType.LOGIN_FAILED,
            user_id,
            request,
            "Password confirmation, account locked",
        )
        await db.commit()
        raise WrongPasswordError()
    await db.commit()
    return stored[1]
