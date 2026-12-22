"""The password step of a sign-in: a session, or the MFA challenge.

The password check and the lockout are in the users module
(`app.modules.users.service.credentials`); steps, commit points and timing:
`documentation/authentication.md#password-checks`. An account with MFA gets
a login challenge instead of a session (`documentation/authentication.md#mfa`).
"""

import secrets
import uuid
from dataclasses import dataclass
from datetime import timedelta

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import set_committed_value

from app.core import get_logger, hash_token, runtime_setting, utcnow
from app.modules.auth import crud
from app.modules.auth.models import LoginChallenge
from app.modules.auth.service._shared import (
    LOGIN_CHALLENGE_TTL_SECONDS,
    AuditEventType,
    audit,
)
from app.modules.auth.service.sessions import audience_details
from app.modules.users import User
from app.modules.users import crud as users_crud
from app.modules.users.models import LoginMethod, SessionAudience
from app.modules.users.schemas import MfaCodeMethod
from app.modules.users.service import (
    check_login_password,
    ensure_login_unchanged,
    refuse_changed_login,
    rehash_password_if_needed,
)

logger = get_logger(__name__)


@dataclass(frozen=True)
class MfaChallenge:
    """A login whose password matched, waiting for its MFA code."""

    token: str
    expires_in: int
    methods: tuple[MfaCodeMethod, ...]


async def authenticate_user(
    db: AsyncSession,
    username: str,
    password: str,
    request: Request | None = None,
) -> User | MfaChallenge:
    """Verify a password login; lock the account after repeated failures.

    See `documentation/authentication.md#login-steps`.

    Args:
        db: The request's session; committed here.
        username: The submitted login name: a username or an email address;
            anything else counts as unknown.
        password: The submitted password.
        request: For the audit rows' client address and user agent.

    Returns:
        The signed-in user, or the MFA challenge if the account has MFA.

    Raises:
        InvalidCredentialsError: Unknown user, wrong password, locked or
            inactive account; one answer for all of them.
    """
    user, stored, method = await check_login_password(db, username, password, request)
    result: User | MfaChallenge
    if await users_crud.has_mfa(db, user.id):
        result = await open_challenge(db, user.id, stored, request, method)
    else:
        await _record_login(db, user, stored, request, method)
        result = user
    # After the commit above: its user row lock must not last over Argon2.
    await rehash_password_if_needed(db, user.id, password, stored)
    if isinstance(result, MfaChallenge):
        logger.info(
            "auth.login_mfa_required", user_id=str(user.id), login_method=method.value
        )
    else:
        logger.info(
            "auth.login_success", user_id=str(user.id), login_method=method.value
        )
    return result


async def _record_login(
    db: AsyncSession,
    user: User,
    stored: users_crud.StoredPassword,
    request: Request | None,
    method: LoginMethod,
) -> None:
    """Reset the counters unless locked or the password changed; commit."""
    last_login_at = await users_crud.record_successful_login(
        db, user.id, stored.changed_at
    )
    if last_login_at is None:
        await refuse_changed_login(db, user.id, request, method)
    # Not marked dirty, so a later flush cannot write these values again.
    set_committed_value(user, "failed_login_attempts", 0)
    set_committed_value(user, "is_locked", False)
    set_committed_value(user, "locked_until", None)
    set_committed_value(user, "last_login_at", last_login_at)
    await audit(
        db,
        AuditEventType.LOGIN_SUCCESS,
        user.id,
        request,
        {"login_method": method.value},
    )
    await db.commit()


async def open_challenge(
    db: AsyncSession,
    user_id: uuid.UUID,
    stored: users_crud.StoredPassword,
    request: Request | None,
    method: LoginMethod,
    audience: SessionAudience = SessionAudience.USER,
) -> MfaChallenge:
    """Write a login challenge for an account with MFA; commit.

    The failure counter is not reset: only the MFA step does that, so a
    known password buys no further code guesses. A lock or a password
    change committed during the verify refuses the login like
    `_record_login`. Only the MFA step of `audience` completes the
    challenge.
    """
    await ensure_login_unchanged(db, user_id, stored, request, method)
    ttl_seconds = runtime_setting(LOGIN_CHALLENGE_TTL_SECONDS, int)
    raw_token = secrets.token_urlsafe(32)
    lifetime = timedelta(seconds=ttl_seconds)
    await crud.create_login_challenge(
        db,
        LoginChallenge(
            user_id=user_id,
            token_hash=hash_token(raw_token),
            expires_at=utcnow() + lifetime,
            password_changed_at=stored.changed_at,
            login_method=method,
            audience=audience,
        ),
    )
    methods = [
        MfaCodeMethod(method.method.value)
        for method in await users_crud.get_confirmed_mfa_methods(db, user_id)
    ]
    if await users_crud.count_unused_recovery_codes(db, user_id):
        methods.append(MfaCodeMethod.RECOVERY_CODE)
    await audit(
        db,
        AuditEventType.LOGIN_PASSWORD_VERIFIED,
        user_id,
        request,
        {"login_method": method.value, **audience_details(audience)},
    )
    await db.commit()
    return MfaChallenge(
        token=raw_token,
        expires_in=ttl_seconds,
        methods=tuple(methods),
    )
