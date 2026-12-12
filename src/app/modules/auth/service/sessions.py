"""Refresh-token sessions: creation, rotation with reuse detection, logout."""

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
    create_access_token,
    get_logger,
    get_settings,
    hash_token,
    hit,
    utcnow,
)
from app.modules.auth.errors import InvalidRefreshTokenError, SessionNotFoundError
from app.modules.auth.service._shared import AMR_PASSWORD, AuditEventType, audit
from app.modules.users import User
from app.modules.users import crud as users_crud
from app.modules.users.errors import InvalidCredentialsError
from app.modules.users.models import Session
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
    """The rotation family of one login: its id, its absolute end and `amr`."""

    id: uuid.UUID
    expires_at: datetime
    # How the login was authenticated (RFC 8176), e.g. `("pwd",)`.
    amr: tuple[str, ...]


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
        family = SessionFamily(
            id=uuid.uuid7(),
            expires_at=now + timedelta(days=settings.SESSION_MAX_LIFETIME_DAYS),
            amr=amr,
        )
    access_lifetime = max(
        timedelta(0),
        min(
            timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES),
            family.expires_at - now,
        ),
    )
    access_token = create_access_token(
        str(user.id), str(family.id), access_lifetime, amr=family.amr
    )

    # The raw token goes to the client only; the session stores its hash.
    raw_refresh = secrets.token_urlsafe(32)
    refresh_expires_at = min(
        now + timedelta(days=settings.REFRESH_TOKEN_EXPIRE_DAYS), family.expires_at
    )
    session = Session(
        id=session_id or uuid.uuid7(),
        user_id=user.id,
        token_hash=hash_token(raw_refresh),
        family_id=family.id,
        expires_at=refresh_expires_at,
        family_expires_at=family.expires_at,
        amr=list(family.amr),
        device_id=bounded_header(request, "x-device-id", DEVICE_HEADER_MAX_LENGTH),
        device_name=bounded_header(request, "x-device-name", DEVICE_HEADER_MAX_LENGTH),
        ip_address=request.client.host if request and request.client else None,
        user_agent=bounded_header(request, "user-agent", USER_AGENT_MAX_LENGTH),
    )
    await users_crud.create_session(db, session)
    await db.commit()

    return SessionTokens(
        access_token=access_token,
        refresh_token=raw_refresh,
        expires_in=int(access_lifetime.total_seconds()),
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
) -> SessionTokens:
    """Rotate a refresh token under the user lock; revoke the family on reuse.

    See `documentation/authentication.md#refresh-rotation` and
    `#reuse-interval`.

    Returns:
        The tokens of the successor session.

    Raises:
        InvalidRefreshTokenError: The token is unknown, expired (its family
            ended included), revoked or reused, or the account is inactive
            or admin-locked.
        RateLimitedError: More than 10 refreshes in a minute for the
            token's session family (live tokens only); nothing was changed.
    """
    token_hash_val = hash_token(raw_token)

    owner = await users_crud.get_session_owner(db, token_hash_val)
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

    successor_id = uuid.uuid7()
    rotated = await users_crud.rotate_session(db, token_hash_val, successor_id)
    if rotated is None:
        sess = await users_crud.get_session_by_token_hash(db, token_hash_val)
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
        SessionFamily(owner.family_id, rotated.expires_at, tuple(rotated.amr)),
        session_id=successor_id,
    )
    logger.info("auth.token_refreshed")
    return tokens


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
        db, sess.id, successor_id, timedelta(seconds=seconds)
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
) -> None:
    """Revoke the session of a refresh token (logout), under the user lock.

    A session revoked already is a no-op, except a replaced one: that is
    reuse, handled like a refresh with it.

    Raises:
        SessionNotFoundError: No session has this token.
        InvalidRefreshTokenError: The token was rotated already (reuse); its
            family is revoked.
    """
    token_hash_val = hash_token(raw_token)
    owner = await users_crud.get_session_owner(db, token_hash_val)
    if owner is None:
        raise SessionNotFoundError
    await users_crud.lock_user(db, owner.user_id)
    sess = await users_crud.get_session_by_token_hash(db, token_hash_val)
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
        {"reason": "logout", "session_id": str(sess.id)},
    )
    await db.commit()
    logger.info("auth.user_logged_out")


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
