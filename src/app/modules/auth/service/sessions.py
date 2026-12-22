"""Refresh-token sessions: creation, rotation with reuse detection, logout.

Every flow serves one audience: the public sign-in (`SessionAudience.USER`)
or the admin sign-in (`ADMIN`); a token of the other is unknown to it. See
`documentation/authentication.md#admin-session`.
"""

import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import NoReturn

from fastapi import Request
from prometheus_client import Counter
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import (
    ActorType,
    AuditValue,
    create_access_token,
    get_logger,
    get_settings,
    hash_token,
    hit,
    platform_roles,
    runtime_setting,
    utcnow,
)
from app.modules.auth.errors import InvalidRefreshTokenError, SessionNotFoundError
from app.modules.auth.service._shared import (
    ACCESS_TOKEN_EXPIRE_MINUTES,
    AMR_PASSWORD,
    REFRESH_TOKEN_EXPIRE_DAYS,
    SESSION_MAX_LIFETIME_DAYS,
    AuditEventType,
    audit,
)
from app.modules.users import User
from app.modules.users import crud as users_crud
from app.modules.users.errors import InvalidCredentialsError
from app.modules.users.models import Session, SessionAudience
from app.modules.users.service import (
    DEVICE_HEADER_MAX_LENGTH,
    USER_AGENT_MAX_LENGTH,
    bounded_header,
)

logger = get_logger(__name__)

REFRESH_TOKEN_REUSE = Counter(
    "auth_refresh_token_reuse_total",
    "Rotated refresh tokens presented again; each revoked its session family.",
)
REFRESH_TOKEN_REUSE_TOLERATED = Counter(
    "auth_refresh_token_reuse_tolerated_total",
    "Previous refresh tokens presented again within the reuse interval; each "
    "got a new pair instead of revoking its family.",
)

# Revocation reasons of a refresh token that was replaced: presenting one
# again is reuse (outside the reuse interval) and revokes the family.
_REPLACED_REASONS = frozenset({"rotated", "superseded"})


@dataclass(frozen=True)
class SessionFamily:
    """The rotation family of one login: what every session of it shares."""

    id: uuid.UUID
    # The family's absolute end.
    expires_at: datetime
    # How the login was authenticated (RFC 8176), e.g. `("pwd",)`.
    amr: tuple[str, ...]
    # The last proof of authentication: the login or the latest step-up.
    auth_time: datetime
    audience: SessionAudience


@dataclass(frozen=True)
class AccessToken:
    """An access token and its lifetime in seconds, as encoded in its `exp`."""

    token: str
    expires_in: int


def issue_access_token(
    user_id: uuid.UUID, family: SessionFamily, now: datetime
) -> AccessToken:
    """Sign an access token of the family; it never outlives the family.

    The audience is the family's: `JWT_AUDIENCE` for a public session,
    `Settings.admin_audience` for an admin session, whose tokens live
    `ADMIN_ACCESS_TOKEN_EXPIRE_MINUTES` instead of the runtime setting
    `auth.access_token_expire_minutes`.
    """
    settings = get_settings()
    admin = family.audience is SessionAudience.ADMIN
    minutes = (
        settings.ADMIN_ACCESS_TOKEN_EXPIRE_MINUTES
        if admin
        else runtime_setting(ACCESS_TOKEN_EXPIRE_MINUTES, int)
    )
    lifetime = max(
        timedelta(0), min(timedelta(minutes=minutes), family.expires_at - now)
    )
    audience = settings.admin_audience if admin else settings.JWT_AUDIENCE
    token = create_access_token(
        str(user_id),
        str(family.id),
        lifetime,
        amr=family.amr,
        audience=audience,
        auth_time=int(family.auth_time.timestamp()),
    )
    return AccessToken(token, int(lifetime.total_seconds()))


def audience_details(audience: SessionAudience) -> dict[str, AuditValue]:
    """Audit details naming an admin session; empty for a public one."""
    return {"audience": audience.value} if audience is SessionAudience.ADMIN else {}


@dataclass(frozen=True)
class SessionTokens:
    """The tokens of a login or a rotation, for the response."""

    access_token: str
    refresh_token: str
    # Lifetime of the access token in seconds, as encoded in its `exp`.
    expires_in: int
    # The cookie's `Max-Age`, so the cookie ends with the token's session.
    refresh_max_age: int


async def create_session_tokens(
    db: AsyncSession,
    user: User,
    request: Request | None = None,
    family: SessionFamily | None = None,
    session_id: uuid.UUID | None = None,
    *,
    amr: tuple[str, ...] = AMR_PASSWORD,
    audience: SessionAudience = SessionAudience.USER,
) -> SessionTokens:
    """Create an access token and a refresh token (persisted as a session).

    Commits the caller's transaction with the new session; for a rotation
    that is the commit of the consumed predecessor too. A new password-only
    login is refused if the account changed since the password check. See
    `documentation/authentication.md#tokens`.

    Args:
        db: The request's session; committed here.
        user: The signed-in user.
        request: For the session's client address, user agent and device.
        family: The rotated session's family; None starts a new one (login).
        session_id: The id the rotated predecessor already points at.
        amr: How a new login was authenticated; a rotation keeps the
            family's.
        audience: The sign-in of a new login: an admin family ends
            `ADMIN_SESSION_MAX_HOURS` after it, a public one
            `auth.session_max_lifetime_days`. A rotation keeps the family's.

    Returns:
        The access token, the raw refresh token and the lifetimes of both.

    Raises:
        InvalidCredentialsError: A password-only login, and since the
            password was checked the account was blocked, its password
            changed, or it confirmed an MFA method.
    """
    if family is None and amr == AMR_PASSWORD:
        await _refuse_changed_password_login(db, user)
    settings = get_settings()
    now = utcnow()
    if family is None:
        lifetime = (
            timedelta(hours=settings.ADMIN_SESSION_MAX_HOURS)
            if audience is SessionAudience.ADMIN
            else timedelta(days=runtime_setting(SESSION_MAX_LIFETIME_DAYS, int))
        )
        family = SessionFamily(
            id=uuid.uuid7(),
            expires_at=now + lifetime,
            amr=amr,
            auth_time=now,
            audience=audience,
        )
    access = issue_access_token(user.id, family, now)

    # The raw token goes to the client only; the session stores its hash.
    raw_refresh = secrets.token_urlsafe(32)
    # Never past the family's end: the session lifetime may be set shorter.
    refresh_days = runtime_setting(REFRESH_TOKEN_EXPIRE_DAYS, int)
    refresh_expires_at = min(now + timedelta(days=refresh_days), family.expires_at)
    session = Session(
        id=session_id or uuid.uuid7(),
        user_id=user.id,
        token_hash=hash_token(raw_refresh),
        family_id=family.id,
        expires_at=refresh_expires_at,
        family_expires_at=family.expires_at,
        amr=list(family.amr),
        audience=family.audience,
        # Always explicit: the column's server default would renew the proof.
        auth_time=family.auth_time,
        device_id=bounded_header(request, "x-device-id", DEVICE_HEADER_MAX_LENGTH),
        device_name=bounded_header(request, "x-device-name", DEVICE_HEADER_MAX_LENGTH),
        ip_address=request.client.host if request and request.client else None,
        user_agent=bounded_header(request, "user-agent", USER_AGENT_MAX_LENGTH),
    )
    await users_crud.create_session(db, session)
    await db.commit()

    return SessionTokens(
        access_token=access.token,
        refresh_token=raw_refresh,
        expires_in=access.expires_in,
        refresh_max_age=max(0, int((refresh_expires_at - now).total_seconds())),
    )


async def _refuse_changed_password_login(db: AsyncSession, user: User) -> None:
    """Refuse a password-only session if the account changed since the login.

    The login committed its success before this transaction, and may have
    rehashed in between. A password reset or change, a block or a TOTP
    setup committed meanwhile revoked the sessions it saw, so this one must
    not appear after it. Under the user lock, the order is fixed. See
    `documentation/authentication.md#mfa`.
    """
    user_id = user.id
    seen = user.password_changed_at
    # Overwrites `user` with the row read under the lock (populate_existing).
    current = await users_crud.lock_and_get_user(db, user_id)
    if current is None or not current.is_active or current.is_admin_locked():
        reason = "account_blocked"
    elif current.password_changed_at != seen:
        reason = "password_changed"
    elif await users_crud.has_mfa(db, user_id):
        reason = "mfa_enabled"
    else:
        return
    await db.rollback()
    logger.warning("auth.login_overtaken", user_id=str(user_id), reason=reason)
    raise InvalidCredentialsError


async def refresh_session(
    db: AsyncSession,
    raw_token: str,
    request: Request | None = None,
    *,
    audience: SessionAudience = SessionAudience.USER,
) -> SessionTokens:
    """Rotate a refresh token under the user lock; revoke the family on reuse.

    See `documentation/authentication.md#refresh-rotation` and
    `#reuse-interval`.

    Args:
        db: The request's session; committed here.
        raw_token: The refresh cookie's value.
        request: For the session's client data and the audit rows.
        audience: The sign-in of the route; a token of the other is unknown.

    Returns:
        The tokens of the successor session.

    Raises:
        InvalidRefreshTokenError: The token is unknown, expired (its family
            ended included), revoked or reused, or the account is inactive
            or admin-locked; for an admin session also when the user holds
            no platform role any more.
        RateLimitedError: More than 10 refreshes in a minute for the
            token's session family (live tokens only); nothing was changed.
    """
    token_hash_val = hash_token(raw_token)

    owner = await users_crud.get_session_owner(db, token_hash_val, audience)
    if owner is None:
        raise InvalidRefreshTokenError
    # Only a live token is counted: a rotated one must always reach the reuse
    # check. Before the user lock, so a refused refresh changes nothing.
    if owner.live:
        await hit("auth.refresh.family", "10/minute", key=str(owner.family_id))

    user = await users_crud.lock_and_get_user(db, owner.user_id)
    # A timed lock does not end sessions; only the admin lock does.
    if user is None or not user.is_active or user.is_admin_locked():
        # Not "rotated": a retry with the same cookie is a plain 401, not reuse.
        revoked = await users_crud.revoke_family(
            db, owner.user_id, owner.family_id, reason="account_disabled"
        )
        logger.warning(
            "auth.refresh_denied_account_disabled",
            user_id=str(owner.user_id),
            revoked_sessions=revoked,
        )
        if user is not None and revoked:
            await audit(
                db,
                AuditEventType.SESSION_REVOKED,
                user.id,
                request,
                {"reason": "account_disabled", "revoked_sessions": revoked},
                actor=ActorType.SYSTEM,
            )
        # Before the refusal, which would roll the revocation back.
        await db.commit()
        raise InvalidRefreshTokenError
    if audience is SessionAudience.ADMIN:
        await _end_admin_family_if_over(db, owner, token_hash_val, user.id, request)

    successor_id = uuid.uuid7()
    rotated = await users_crud.rotate_session(
        db, token_hash_val, successor_id, audience
    )
    if rotated is None:
        sess = await users_crud.get_session_by_token_hash(db, token_hash_val, audience)
        if sess is not None and sess.revoke_reason == "rotated":
            rotated = await _tolerate_reuse(db, sess, successor_id, request)
        if rotated is None:
            if sess is not None and sess.revoke_reason in _REPLACED_REASONS:
                await _revoke_reused_family(db, sess, request)
            await db.rollback()  # end the transaction: releases the user lock
            raise InvalidRefreshTokenError

    # Commits the old and the new session together.
    tokens = await create_session_tokens(
        db,
        user,
        request,
        SessionFamily(
            id=owner.family_id,
            expires_at=rotated.expires_at,
            amr=tuple(rotated.amr),
            # Copied, never renewed: only a step-up proves a factor again.
            auth_time=rotated.auth_time,
            audience=audience,
        ),
        session_id=successor_id,
    )
    logger.info("auth.token_refreshed", audience=audience.value)
    return tokens


async def _end_admin_family_if_over(
    db: AsyncSession,
    owner: users_crud.SessionOwner,
    token_hash: str,
    user_id: uuid.UUID,
    request: Request | None,
) -> None:
    """End an admin session that is idle or whose user lost every platform role.

    Idle means no token issued (sign-in, refresh, step-up) for
    `ADMIN_SESSION_IDLE_MINUTES`; see
    `documentation/authentication.md#admin-session`. The caller holds the
    user lock.

    Raises:
        InvalidRefreshTokenError: The session was ended.
    """
    idle = timedelta(minutes=get_settings().ADMIN_SESSION_IDLE_MINUTES)
    if await users_crud.is_session_idle(db, token_hash, SessionAudience.ADMIN, idle):
        reason = "admin_idle_timeout"
    elif not await platform_roles(db, user_id):
        reason = "platform_role_ended"
    else:
        return
    revoked = await users_crud.revoke_family(
        db, owner.user_id, owner.family_id, reason=reason
    )
    logger.info(
        "auth.admin_session_ended",
        user_id=str(owner.user_id),
        reason=reason,
        revoked_sessions=revoked,
    )
    if revoked:
        await audit(
            db,
            AuditEventType.SESSION_REVOKED,
            owner.user_id,
            request,
            {
                "reason": reason,
                "revoked_sessions": revoked,
                **audience_details(SessionAudience.ADMIN),
            },
            actor=ActorType.SYSTEM,
        )
    # Before the refusal, which would roll the revocation back.
    await db.commit()
    raise InvalidRefreshTokenError


async def _tolerate_reuse(
    db: AsyncSession,
    sess: Session,
    successor_id: uuid.UUID,
    request: Request | None,
) -> users_crud.RotatedFamily | None:
    """Give a new pair to a rotated token presented again within the interval.

    Once, and only while its successor is unused; audited and counted. See
    `documentation/authentication.md#reuse-interval`.

    Returns:
        The family's end and `amr` for the new pair, or None if the reuse is
        not tolerated (interval 0 or over, successor already used or revoked).
    """
    seconds = get_settings().REFRESH_TOKEN_REUSE_INTERVAL_SECONDS
    if seconds == 0:
        return None
    rotated = await users_crud.supersede_successor(
        db, sess.id, successor_id, timedelta(seconds=seconds), sess.audience
    )
    if rotated is None:
        return None
    REFRESH_TOKEN_REUSE_TOLERATED.inc()
    logger.warning(
        "auth.refresh_reuse_tolerated",
        user_id=str(sess.user_id),
        family_id=str(sess.family_id),
    )
    await audit(
        db,
        AuditEventType.REFRESH_REUSE_TOLERATED,
        sess.user_id,
        request,
        {"family_id": str(sess.family_id), "interval_seconds": seconds},
    )
    return rotated


async def _revoke_reused_family(
    db: AsyncSession, sess: Session, request: Request | None
) -> NoReturn:
    """Revoke the family of a replaced refresh token presented again.

    A theft signal (RFC 9700 section 4.14.2), on refresh and on logout alike.

    Raises:
        InvalidRefreshTokenError: Always.
    """
    REFRESH_TOKEN_REUSE.inc()
    logger.warning(
        "auth.token_reuse_detected",
        family_id=str(sess.family_id),
        user_id=str(sess.user_id),
    )
    revoked = await users_crud.revoke_family(
        db, sess.user_id, sess.family_id, reason="reuse_detected"
    )
    await audit(
        db,
        AuditEventType.SESSION_REVOKED,
        sess.user_id,
        request,
        {
            "reason": "reuse_detected",
            "family_id": str(sess.family_id),
            "revoked_sessions": revoked,
        },
        actor=ActorType.SYSTEM,
    )
    # Before the refusal, which would roll the revocation back.
    await db.commit()
    raise InvalidRefreshTokenError(
        "Token reuse detected – all sessions revoked"  # noqa: RUF001 - response text, unchanged
    )


async def logout_session(
    db: AsyncSession,
    raw_token: str,
    request: Request | None = None,
    *,
    audience: SessionAudience = SessionAudience.USER,
) -> None:
    """Revoke the session of a refresh token (logout), under the user lock.

    A session revoked already is a no-op, except a replaced one: that is
    reuse, handled like a refresh with it. Only a session of `audience`.

    Raises:
        SessionNotFoundError: No session has this token.
        InvalidRefreshTokenError: The token was rotated already (reuse); its
            family is revoked.
    """
    token_hash_val = hash_token(raw_token)
    owner = await users_crud.get_session_owner(db, token_hash_val, audience)
    if owner is None:
        raise SessionNotFoundError
    await users_crud.lock_user(db, owner.user_id)
    sess = await users_crud.get_session_by_token_hash(db, token_hash_val, audience)
    if sess is None:
        await db.rollback()
        raise SessionNotFoundError
    if sess.is_revoked:
        if sess.revoke_reason in _REPLACED_REASONS:
            await _revoke_reused_family(db, sess, request)
        await db.rollback()
        return
    await users_crud.revoke_active_session(db, sess.id, reason="logout")
    await audit(
        db,
        AuditEventType.SESSION_REVOKED,
        sess.user_id,
        request,
        {
            "reason": "logout",
            "session_id": str(sess.id),
            **audience_details(audience),
        },
    )
    await db.commit()
    logger.info("auth.user_logged_out", audience=audience.value)


async def logout_all_sessions(
    db: AsyncSession,
    user_id: uuid.UUID,
    request: Request | None = None,
) -> int:
    """Revoke every session of the user (all devices).

    Returns:
        The number of revoked sessions.
    """
    revoked = await users_crud.revoke_user_sessions(db, user_id, reason="logout_all")
    await audit(
        db,
        AuditEventType.SESSION_REVOKED,
        user_id,
        request,
        {"reason": "logout_all", "revoked_sessions": revoked},
    )
    await db.commit()
    logger.info("auth.logout_all", user_id=str(user_id), revoked_sessions=revoked)
    return revoked
