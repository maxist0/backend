"""The MFA step of a sign-in: a login challenge and one code.

The same step finishes the public and the admin sign-in, each only with a
challenge of its own audience. See `documentation/authentication.md#mfa`
and `#admin-session`.
"""

from dataclasses import dataclass
from typing import NoReturn

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import set_committed_value

from app.core import (
    ActorType,
    AuditValue,
    get_logger,
    hash_token,
    platform_roles,
    publish,
    runtime_setting,
)
from app.modules.auth import crud
from app.modules.auth.errors import InvalidMfaCodeError, LoginChallengeInvalidError
from app.modules.auth.service._shared import (
    AMR_RECOVERY_CODE,
    AMR_TOTP,
    LOGIN_CHALLENGE_MAX_ATTEMPTS,
    RECOVERY_CODE_USED,
    AuditEventType,
    audit,
)
from app.modules.auth.service.sessions import (
    SessionTokens,
    audience_details,
    create_session_tokens,
)
from app.modules.users import User
from app.modules.users import crud as users_crud
from app.modules.users.models import SessionAudience
from app.modules.users.schemas import MfaCodeMethod
from app.modules.users.service import check_code, count_wrong_mfa_code

logger = get_logger(__name__)

_AMR = {
    MfaCodeMethod.TOTP: AMR_TOTP,
    MfaCodeMethod.RECOVERY_CODE: AMR_RECOVERY_CODE,
}


@dataclass(frozen=True)
class MfaLogin:
    """A completed MFA sign-in: the user and the session's tokens."""

    user: User
    tokens: SessionTokens


async def complete_mfa_login(
    db: AsyncSession,
    challenge_token: str,
    method: MfaCodeMethod,
    code: str,
    request: Request | None = None,
    *,
    audience: SessionAudience = SessionAudience.USER,
) -> MfaLogin:
    """Finish a sign-in with the challenge of its password step and one code.

    Args:
        db: The request's session; committed here.
        challenge_token: From the answer of `POST /auth/login` (or of
            `POST /admin/auth/login` for the admin sign-in).
        method: What `code` is.
        code: A TOTP code or a recovery code.
        request: For the session and the audit rows.
        audience: The sign-in of the route: only its challenges count, and
            the session gets this audience.

    Returns:
        The signed-in user and the new session's tokens.

    Raises:
        LoginChallengeInvalidError: The challenge is unknown (of the other
            audience included), used, expired or out of attempts, or the
            account was blocked or its password changed since the password
            step; for the admin sign-in also when the user holds no platform
            role any more.
        InvalidMfaCodeError: The code is wrong or used; counted like a
            wrong password.
    """
    attempt = await crud.take_challenge_attempt(
        db,
        hash_token(challenge_token),
        runtime_setting(LOGIN_CHALLENGE_MAX_ATTEMPTS, int),
        audience,
    )
    if attempt is None:
        logger.info("auth.login_challenge_refused", reason="not_live")
        raise LoginChallengeInvalidError

    # Lock order: login_challenges before users.
    user = await users_crud.lock_and_get_user(db, attempt.user_id)
    refusal = _refusal(user, attempt)
    if user is None or refusal is not None:
        await db.rollback()
        logger.info(
            "auth.login_challenge_refused",
            user_id=str(attempt.user_id),
            reason=refusal,
        )
        raise LoginChallengeInvalidError
    if audience is SessionAudience.ADMIN and not await platform_roles(db, user.id):
        await _refuse_admin_without_role(db, user, request)

    if not await check_code(db, user.id, method, code):
        await count_wrong_mfa_code(
            db,
            user.id,
            request,
            actor=ActorType.ANONYMOUS,
            context="login",
            login_method=attempt.login_method,
        )
        raise InvalidMfaCodeError

    await crud.consume_challenge(db, attempt.id)
    last_login_at = await users_crud.record_successful_login(
        db, user.id, attempt.password_changed_at
    )
    if last_login_at is None:  # pragma: no cover - excluded under the user lock
        await db.rollback()
        raise LoginChallengeInvalidError
    # Not marked dirty, so a later flush cannot write these values again.
    set_committed_value(user, "failed_login_attempts", 0)
    set_committed_value(user, "is_locked", False)
    set_committed_value(user, "locked_until", None)
    set_committed_value(user, "last_login_at", last_login_at)
    details: dict[str, AuditValue] = {"mfa": method.value}
    if attempt.login_method is not None:
        details["login_method"] = attempt.login_method.value
    event = (
        AuditEventType.ADMIN_LOGIN_SUCCESS
        if audience is SessionAudience.ADMIN
        else AuditEventType.LOGIN_SUCCESS
    )
    await audit(db, event, user.id, request, details)
    if method is MfaCodeMethod.RECOVERY_CODE:
        await publish(db, RECOVERY_CODE_USED, user_id=str(user.id))
    # Commits the challenge, the counters, the audit event and the session.
    tokens = await create_session_tokens(
        db, user, request, amr=_AMR[method], audience=audience
    )
    logger.info(
        "auth.admin_login_success"
        if audience is SessionAudience.ADMIN
        else "auth.login_success",
        user_id=str(user.id),
        mfa=method.value,
        login_method=attempt.login_method.value if attempt.login_method else None,
    )
    return MfaLogin(user=user, tokens=tokens)


async def _refuse_admin_without_role(
    db: AsyncSession, user: User, request: Request | None
) -> NoReturn:
    """Refuse the admin MFA step of a user whose platform roles ended meanwhile.

    Raises:
        LoginChallengeInvalidError: Always; the client signs in again.
    """
    user_id = user.id
    await db.rollback()  # releases the user lock
    await audit(
        db,
        AuditEventType.ADMIN_LOGIN_FAILED,
        user_id,
        request,
        {"reason": "no_platform_role", "step": "mfa"},
        actor=ActorType.ANONYMOUS,
    )
    await db.commit()
    logger.info(
        "auth.login_challenge_refused",
        user_id=str(user_id),
        reason="no_platform_role",
        **audience_details(SessionAudience.ADMIN),
    )
    raise LoginChallengeInvalidError


def _refusal(user: User | None, attempt: crud.ChallengeAttempt) -> str | None:
    """Why the account of a challenge may not finish signing in, or None."""
    if user is None:
        return "unknown_user"
    if not user.is_active:
        return "inactive"
    if user.is_lock_active():
        return "locked"
    if user.password_changed_at != attempt.password_changed_at:
        return "password_changed"
    return None
