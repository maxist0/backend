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
from app.modules.auth import crud
from app.modules.auth.errors import InvalidRefreshTokenError, SessionNotFoundError
from app.modules.auth.models import Session
from app.modules.auth.service._shared import (
    DEVICE_HEADER_MAX_LENGTH,
    USER_AGENT_MAX_LENGTH,
    AuditEventType,
    audit,
    bounded_header,
)
from app.modules.users import User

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
    """The rotation family of one login: its id and its absolute end."""

    id: uuid.UUID
    expires_at: datetime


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
) -> SessionTokens:
    """Create an access token and a refresh token (persisted as a session).

    Commits the caller's transaction with the new session; for a rotation
    that is the commit of the consumed predecessor too. See
    `documentation/authentication.md#tokens`.

    Args:
        db: The request's session; committed here.
        user: The signed-in user.
        request: For the session's client address, user agent and device.
        family: The rotated session's family; None starts a new one (login).
        session_id: The id the rotated predecessor already points at.

    Returns:
        The access token, the raw refresh token and the lifetimes of both.
    """
    settings = get_settings()
    now = utcnow()
    if family is None:
        family = SessionFamily(
            id=uuid.uuid7(),
            expires_at=now + timedelta(days=settings.SESSION_MAX_LIFETIME_DAYS),
        )
    access_lifetime = max(
        timedelta(0),
        min(
            timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES),
            family.expires_at - now,
        ),
    )
    access_token = create_access_token(str(user.id), str(family.id), access_lifetime)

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
        device_id=bounded_header(request, "x-device-id", DEVICE_HEADER_MAX_LENGTH),
        device_name=bounded_header(request, "x-device-name", DEVICE_HEADER_MAX_LENGTH),
        ip_address=request.client.host if request and request.client else None,
        user_agent=bounded_header(request, "user-agent", USER_AGENT_MAX_LENGTH),
    )
    await crud.create_session(db, session)
    await db.commit()

    return SessionTokens(
        access_token=access_token,
        refresh_token=raw_refresh,
        expires_in=int(access_lifetime.total_seconds()),
        refresh_max_age=max(0, int((refresh_expires_at - now).total_seconds())),
    )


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

    owner = await crud.get_session_owner(db, token_hash_val)
    if owner is None:
        raise InvalidRefreshTokenError()
    # Only a live token is counted: a rotated one must always reach the reuse
    # check. Before the user lock, so a refused refresh changes nothing.
    if owner.live:
        await hit("auth.refresh.family", "10/minute", key=str(owner.family_id))

    user = await crud.lock_and_get_user(db, owner.user_id)
    # A timed lock does not end sessions; only the admin lock does.
    if user is None or not user.is_active or user.is_admin_locked():
        # Not "rotated": a retry with the same cookie is a plain 401, not reuse.
        revoked = await crud.revoke_family(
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
        raise InvalidRefreshTokenError()

    successor_id = uuid.uuid7()
    family_expires_at = await crud.rotate_session(db, token_hash_val, successor_id)
    if family_expires_at is None:
        sess = await crud.get_session_by_token_hash(db, token_hash_val)
        if sess is not None and sess.revoke_reason == "rotated":
            family_expires_at = await _tolerate_reuse(db, sess, successor_id, request)
        if family_expires_at is None:
            if sess is not None and sess.revoke_reason in _REPLACED_REASONS:
                await _revoke_reused_family(db, sess, request)
            await db.rollback()  # end the transaction: releases the user lock
            raise InvalidRefreshTokenError()

    # Commits the old and the new session together.
    tokens = await create_session_tokens(
        db,
        user,
        request,
        SessionFamily(owner.family_id, family_expires_at),
        session_id=successor_id,
    )
    logger.info("auth.token_refreshed")
    return tokens


async def _tolerate_reuse(
    db: AsyncSession,
    sess: Session,
    successor_id: uuid.UUID,
    request: Request | None,
) -> datetime | None:
    """Give a new pair to a rotated token presented again within the interval.

    Once, and only while its successor is unused; audited and counted. See
    `documentation/authentication.md#reuse-interval`.

    Returns:
        The family's end for the new pair, or None if the reuse is not
        tolerated (interval 0 or over, successor already used or revoked).
    """
    seconds = get_settings().REFRESH_TOKEN_REUSE_INTERVAL_SECONDS
    if seconds == 0:
        return None
    family_expires_at = await crud.supersede_successor(
        db, sess.id, successor_id, timedelta(seconds=seconds)
    )
    if family_expires_at is None:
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
    return family_expires_at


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
    revoked = await crud.revoke_family(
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
    owner = await crud.get_session_owner(db, token_hash_val)
    if owner is None:
        raise SessionNotFoundError()
    await crud.lock_user(db, owner.user_id)
    sess = await crud.get_session_by_token_hash(db, token_hash_val)
    if sess is None:
        await db.rollback()
        raise SessionNotFoundError()
    if sess.is_revoked:
        if sess.revoke_reason in _REPLACED_REASONS:
            await _revoke_reused_family(db, sess, request)
        await db.rollback()
        return
    await crud.revoke_active_session(db, sess.id, reason="logout")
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
    revoked = await crud.revoke_user_sessions(db, user_id, reason="logout_all")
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
