"""The admin sign-in's password step and the step-up of an admin session.

The MFA step, the refresh and the logout are the public flows with the
audience `admin` (`mfa_login.py`, `sessions.py`). See
`documentation/authentication.md#admin-session` and `#step-up`, ADR 0021.
"""

import uuid

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import (
    ActorType,
    Unauthorized,
    get_logger,
    platform_roles,
    publish,
    utcnow,
)
from app.modules.auth.service._shared import (
    RECOVERY_CODE_USED,
    AuditEventType,
    audit,
)
from app.modules.auth.service.login import MfaChallenge, open_challenge
from app.modules.auth.service.sessions import (
    AccessToken,
    SessionFamily,
    issue_access_token,
)
from app.modules.users import crud as users_crud
from app.modules.users.errors import InvalidCredentialsError, WrongMfaCodeError
from app.modules.users.models import SessionAudience
from app.modules.users.schemas import MfaCodeMethod
from app.modules.users.service import (
    check_code,
    check_login_password,
    count_wrong_mfa_code,
    rehash_password_if_needed,
)

logger = get_logger(__name__)


async def authenticate_admin(
    db: AsyncSession,
    username: str,
    password: str,
    request: Request | None = None,
) -> MfaChallenge:
    """Check the password of an admin sign-in and open its MFA challenge.

    Only an account that holds a platform role now and has a confirmed
    second factor gets a challenge; every other one gets the answer of a
    wrong password, without a failed attempt counted. The admin sign-in
    never ends here: the session comes from the MFA step.

    Args:
        db: The request's session; committed here.
        username: The submitted login name: a username or an email address.
        password: The submitted password.
        request: For the audit rows' client address and user agent.

    Returns:
        The challenge, of the audience `admin`.

    Raises:
        InvalidCredentialsError: Unknown user, wrong password, locked or
            inactive account, no platform role or no second factor; one
            answer for all of them.
    """
    user, stored, method = await check_login_password(db, username, password, request)
    if not await platform_roles(db, user.id):
        reason = "no_platform_role"
    elif not await users_crud.has_mfa(db, user.id):
        reason = "no_mfa"
    else:
        reason = None
    if reason is not None:
        # The reason goes into the audit trail only: the answer is the 401 of
        # a wrong password, so it tells nobody which accounts are staff.
        await audit(
            db,
            AuditEventType.ADMIN_LOGIN_FAILED,
            user.id,
            request,
            {"reason": reason, "login_method": method.value},
            actor=ActorType.ANONYMOUS,
        )
        await db.commit()
        logger.warning("auth.admin_login_refused", user_id=str(user.id), reason=reason)
        raise InvalidCredentialsError
    challenge = await open_challenge(
        db, user.id, stored, request, method, SessionAudience.ADMIN
    )
    # After the commit above: its user row lock must not last over Argon2.
    await rehash_password_if_needed(db, user.id, password, stored)
    logger.info(
        "auth.admin_login_mfa_required",
        user_id=str(user.id),
        login_method=method.value,
    )
    return challenge


async def step_up(
    db: AsyncSession,
    user_id: uuid.UUID,
    family_id: uuid.UUID,
    method: MfaCodeMethod,
    code: str,
    request: Request | None = None,
) -> AccessToken:
    """Renew an admin session's `auth_time` with one MFA code.

    Under the user lock, in the lock order: the session row, then the code
    (`mfa_methods`, `mfa_recovery_codes`). A wrong code is counted like a
    wrong password; a right one resets the counter. See
    `documentation/authentication.md#step-up`.

    Args:
        db: The request's session; committed here.
        user_id: The admin.
        family_id: The admin session (`sid` of the access token).
        method: What `code` is.
        code: A TOTP code or a recovery code.
        request: For the audit rows.

    Returns:
        A new access token of the same session with the new `auth_time`;
        the refresh token stays.

    Raises:
        Unauthorized: The session has ended, or the account is gone,
            deactivated or admin-locked.
        WrongMfaCodeError: The code is wrong or used, or a timed lock is
            active (refused without checking the code).
    """
    user = await users_crud.lock_and_get_user(db, user_id)
    if user is None or not user.is_active or user.is_admin_locked():
        await db.rollback()
        raise Unauthorized("Invalid or expired access token")
    if user.is_lock_active():
        await db.rollback()
        logger.info("auth.step_up_refused", user_id=str(user_id), reason="locked")
        raise WrongMfaCodeError
    now = utcnow()
    renewed = await users_crud.renew_auth_time(
        db, user_id, family_id, SessionAudience.ADMIN, now
    )
    if renewed is None:
        await db.rollback()
        logger.info(
            "auth.step_up_refused", user_id=str(user_id), reason="session_ended"
        )
        raise Unauthorized("The session has ended; sign in again")
    if not await check_code(db, user_id, method, code):
        # Undoes the renewed `auth_time`; the failure is counted on its own.
        await db.rollback()
        await count_wrong_mfa_code(
            db, user_id, request, actor=ActorType.USER, context="step_up"
        )
        raise WrongMfaCodeError
    if not await users_crud.reset_failed_logins(
        db, user_id
    ):  # pragma: no cover - excluded under the user lock
        await db.rollback()
        raise WrongMfaCodeError
    await audit(db, AuditEventType.STEP_UP, user_id, request, {"mfa": method.value})
    if method is MfaCodeMethod.RECOVERY_CODE:
        await publish(db, RECOVERY_CODE_USED, user_id=str(user_id))
    await db.commit()
    logger.info("auth.step_up", user_id=str(user_id), mfa=method.value)
    return issue_access_token(
        user_id,
        SessionFamily(
            id=family_id,
            expires_at=renewed.expires_at,
            amr=tuple(renewed.amr),
            auth_time=renewed.auth_time,
            audience=SessionAudience.ADMIN,
        ),
        now,
    )
