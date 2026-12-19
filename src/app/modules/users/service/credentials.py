"""Password checks with lockout: the login's password step and the confirmation.

Steps, commit points and timing: `documentation/authentication.md#password-checks`.
The sign-in flow that uses them is in the auth module.
"""

import secrets
import uuid
from datetime import datetime
from typing import NamedTuple, NoReturn

from fastapi import Request
from prometheus_client import Counter
from sqlalchemy.ext.asyncio import AsyncSession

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
from app.modules.users import crud
from app.modules.users.errors import (
    InvalidCredentialsError,
    PasswordUnchangedError,
    WrongPasswordError,
)
from app.modules.users.models import LoginMethod, User, lock_is_active
from app.modules.users.schemas import parse_login_name
from app.modules.users.service._shared import ACCOUNT_LOCKED, AuditEventType, audit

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


class VerifiedPassword(NamedTuple):
    """A login whose password matched: user, verified credential, login method."""

    user: User
    stored: crud.StoredPassword
    method: LoginMethod


async def check_login_password(
    db: AsyncSession,
    username: str,
    password: str,
    request: Request | None = None,
) -> VerifiedPassword:
    """Verify the password of a login; lock the account after repeated failures.

    Steps 1 to 5 of `documentation/authentication.md#login-steps`; the sign-in
    flow (auth module) records the success or opens the MFA challenge.

    Args:
        db: The request's session; committed on every refusal.
        username: The submitted login name: a username or an email address
            (`parse_login_name`); anything else counts as unknown.
        password: The submitted password.
        request: For the audit rows' client address and user agent.

    Returns:
        The user, the verified credential with its version, and the login
        method.

    Raises:
        InvalidCredentialsError: Unknown user, wrong password, locked or
            inactive account; one answer for all of them.
    """
    user, method = await _find_user(db, username, password)
    if user.is_locked:
        await _refuse_or_lift_lock(db, user, request, method)
    if not user.is_active:
        await _refuse_inactive(user.id, password, method)
    stored = await _check_password_admitted(db, user.id, password, request, method)
    return VerifiedPassword(user, stored, method)


async def refuse_changed_login(
    db: AsyncSession,
    user_id: uuid.UUID,
    request: Request | None,
    login_method: LoginMethod,
) -> NoReturn:
    """Refuse a login whose success `UPDATE` found a lock or a new password.

    Audits the reason and commits; no timing wait, the request ran a real
    verify already.

    Raises:
        InvalidCredentialsError: Always.
    """
    lock = await crud.get_lock_state(db, user_id)
    if lock is None or lock_is_active(lock.is_locked, lock.locked_until):
        await _record_locked_login(
            db, user_id, lock.locked_until if lock else None, request, login_method
        )
    else:
        await _record_outdated_password_login(db, user_id, request, login_method)
    raise InvalidCredentialsError


async def ensure_login_unchanged(
    db: AsyncSession,
    user_id: uuid.UUID,
    stored: crud.StoredPassword,
    request: Request | None,
    login_method: LoginMethod,
) -> None:
    """Refuse a login if a lock or a password change committed during the verify.

    What the success `UPDATE` of a plain login checks, for a login that
    goes on to the MFA step without resetting the failure counter.

    Raises:
        InvalidCredentialsError: Locked meanwhile, or the password changed.
    """
    lock = await crud.get_lock_state(db, user_id)
    if lock is None or lock_is_active(lock.is_locked, lock.locked_until):
        await _record_locked_login(
            db, user_id, lock.locked_until if lock else None, request, login_method
        )
        raise InvalidCredentialsError
    current = await crud.get_password_version(db, user_id)
    if current is None or current.changed_at != stored.changed_at:
        await _record_outdated_password_login(db, user_id, request, login_method)
        raise InvalidCredentialsError


async def rehash_password_if_needed(
    db: AsyncSession, user_id: uuid.UUID, password: str, stored: crud.StoredPassword
) -> None:
    """Store a verified password with the current Argon2 parameters; best effort.

    Call it after the login's commit: no row lock may last over Argon2.
    """
    if password_needs_rehash(stored.password_hash):
        await _rehash_password(db, user_id, password, stored.password_hash)


async def _find_user(
    db: AsyncSession, login_name: str, password: str
) -> tuple[User, LoginMethod]:
    """Return the user a username or email address names; refuse an unknown name.

    One lookup in every case, and the same refusal: an unknown username, an
    unknown address and a name that is neither cost the same and answer the
    same, so no answer tells which accounts exist.
    """
    # Never looked up outside the username pattern: `lower()` in the database
    # could fold it onto another user's ASCII username.
    parsed = parse_login_name(login_name)
    user: User | None = None
    if parsed is not None and parsed.method is LoginMethod.USERNAME:
        user = await crud.get_user_by_username(db, parsed.value)
    elif parsed is not None:
        user = await crud.get_user_by_email(db, parsed.value)
    if parsed is None or user is None:
        await equalize_password_timing(password)
        LOGIN_FAILURES.labels(reason="unknown_user").inc()
        logger.warning(
            "auth.login_attempt_unknown_user",
            login_method=parsed.method.value if parsed else "invalid",
        )
        raise InvalidCredentialsError
    return user, parsed.method


async def _refuse_or_lift_lock(
    db: AsyncSession, user: User, request: Request | None, login_method: LoginMethod
) -> None:
    """Refuse an active lock; lift an expired timed lock and commit."""
    if user.is_lock_active():
        await _record_locked_login(
            db, user.id, user.locked_until, request, login_method
        )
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


async def _refuse_inactive(
    user_id: uuid.UUID, password: str, login_method: LoginMethod
) -> NoReturn:
    """Refuse an inactive account like a wrong password."""
    await equalize_password_timing(password)
    LOGIN_FAILURES.labels(reason="inactive").inc()
    logger.warning(
        "auth.login_attempt_inactive_account",
        user_id=str(user_id),
        login_method=login_method.value,
    )
    raise InvalidCredentialsError


async def _check_password_admitted(
    db: AsyncSession,
    user_id: uuid.UUID,
    password: str,
    request: Request | None,
    login_method: LoginMethod,
) -> crud.StoredPassword:
    """Verify the password under the admission limiter; refuse a lock or a failure."""
    async with login_admission_limiter():
        result = await _check_password(db, user_id, password, request, login_method)
    # Outside the limiter: the timing wait must not hold an admission slot.
    if result is None:
        await _refuse_locked_login()
    if isinstance(result, crud.FailedLogin):
        await _refuse_wrong_password(db, user_id, result, request, login_method)
    return result


async def _check_password(
    db: AsyncSession,
    user_id: uuid.UUID,
    password: str,
    request: Request | None,
    login_method: LoginMethod,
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
        raise InvalidCredentialsError
    if lock_is_active(lock.is_locked, lock.locked_until):
        await _record_locked_login(
            db, user_id, lock.locked_until, request, login_method
        )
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
    login_method: LoginMethod,
) -> NoReturn:
    """Count, audit and refuse a wrong login password; record a new lock."""
    LOGIN_FAILURES.labels(reason="invalid_password").inc()
    logger.warning(
        "auth.login_failed",
        user_id=str(user_id),
        attempts=failure.attempts,
        login_method=login_method.value,
    )
    await record_failure(
        db,
        user_id,
        failure,
        request,
        actor=ActorType.ANONYMOUS,
        context="login",
        login_method=login_method,
    )
    raise InvalidCredentialsError


async def record_failure(  # noqa: PLR0913 - the facts of one audited failure
    db: AsyncSession,
    user_id: uuid.UUID,
    failure: crud.FailedLogin,
    request: Request | None,
    *,
    actor: ActorType,
    context: str,
    reason: str = "wrong_password",
    login_method: LoginMethod | None = None,
) -> None:
    """Audit and commit a wrong password or code, or the lock it set.

    `context` names the check (`login`, `password_confirmation`,
    `mfa_confirmation`); `reason` what was wrong
    (`wrong_password`, `wrong_mfa_code`); `login_method` how a login named
    the account.
    """
    details: dict[str, AuditValue] = {"context": context, "attempts": failure.attempts}
    if login_method is not None:
        details["login_method"] = login_method.value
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
            {**details, "reason": reason},
            actor=actor,
        )
        await db.commit()


async def count_wrong_mfa_code(
    db: AsyncSession,
    user_id: uuid.UUID,
    request: Request | None,
    *,
    actor: ActorType,
    context: str,
    login_method: LoginMethod | None = None,
) -> None:
    """Count a wrong MFA code like a wrong password; commit.

    Same counter, lock and lock notice as a password; `login_method` for the
    MFA step of a login. See `documentation/authentication.md#mfa`.
    """
    settings = get_settings()
    failure = (
        await crud.register_failed_login(
            db, user_id, settings.LOGIN_MAX_ATTEMPTS, settings.LOGIN_LOCKOUT_SECONDS
        )
        or _NOT_COUNTED
    )
    logger.warning(
        "auth.mfa_code_failed",
        user_id=str(user_id),
        context=context,
        attempts=failure.attempts,
    )
    await record_failure(
        db,
        user_id,
        failure,
        request,
        actor=actor,
        context=context,
        reason="wrong_mfa_code",
        login_method=login_method,
    )


async def _record_locked_login(
    db: AsyncSession,
    user_id: uuid.UUID,
    locked_until: datetime | None,
    request: Request | None,
    login_method: LoginMethod,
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
            "login_method": login_method.value,
        },
        actor=ActorType.ANONYMOUS,
    )
    await db.commit()
    logger.warning(
        "auth.login_attempt_locked_account",
        user_id=str(user_id),
        remaining_seconds=remaining,
        login_method=login_method.value,
    )


async def _refuse_locked_login() -> NoReturn:
    """Refuse a locked account like a wrong password, without running Argon2."""
    await wait_like_password_verify()
    raise InvalidCredentialsError


async def _record_outdated_password_login(
    db: AsyncSession,
    user_id: uuid.UUID,
    request: Request | None,
    login_method: LoginMethod,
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
        {
            "context": "login",
            "reason": "password_changed_meanwhile",
            "login_method": login_method.value,
        },
        actor=ActorType.ANONYMOUS,
    )
    await db.commit()
    logger.warning(
        "auth.login_credentials_changed",
        user_id=str(user_id),
        login_method=login_method.value,
    )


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

    Commits its writes, a refusal included. A right password resets the
    failure counter, except on an account with MFA. See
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
        raise WrongPasswordError

    stored = await _verified_password(db, user_id, password)
    if stored is None:
        await _refuse_wrong_confirmation(db, user_id, request)

    if new_password is not None and secrets.compare_digest(
        new_password.encode(), password.encode()
    ):
        # Before any write: the refusal keeps no idempotency key.
        logger.info("auth.password_change_unchanged", user_id=str(user_id))
        raise PasswordUnchangedError

    if await crud.has_mfa(db, user_id):
        # With MFA only a right code resets the counter: a known
        # password must not wipe the code guesses counted so far.
        lock = await crud.get_lock_state(db, user_id)
        if lock is None or lock_is_active(lock.is_locked, lock.locked_until):
            await _audit_locked_confirmation(db, user_id, request)
            raise WrongPasswordError
    # A lock committed by a parallel wrong guess meanwhile still wins.
    elif not await crud.reset_failed_logins(db, user_id):
        await _audit_locked_confirmation(db, user_id, request)
        raise WrongPasswordError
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
    await record_failure(
        db,
        user_id,
        failure,
        request,
        actor=ActorType.USER,
        context="password_confirmation",
    )
    raise WrongPasswordError
