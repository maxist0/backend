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
    create_access_token,
    get_logger,
    get_settings,
    hash_token,
    hit,
    utcnow,
)
from app.modules.auth import crud
from app.modules.auth.errors import InvalidRefreshTokenError, SessionNotFoundError
from app.modules.auth.models import AuditEventType, Session
from app.modules.auth.service._shared import (
    DEVICE_HEADER_MAX_LENGTH,
    USER_AGENT_MAX_LENGTH,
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
    # Seconds until the refresh token's session expires: the cookie's
    # `Max-Age`, so the cookie ends with the token.
    refresh_max_age: int


async def create_session_tokens(
    db: AsyncSession,
    user: User,
    request: Request | None = None,
    family: SessionFamily | None = None,
    session_id: uuid.UUID | None = None,
) -> SessionTokens:
    """Create an access token and a refresh token (persisted as a session).

    Without `family` (a login) the session starts a new family that ends
    `SESSION_MAX_LIFETIME_DAYS` from now. A rotation passes the family of
    the rotated session; the new session expires after
    `REFRESH_TOKEN_EXPIRE_DAYS`, and the access token after
    `ACCESS_TOKEN_EXPIRE_MINUTES`, but neither after the family's end.

    Commits the caller's transaction with the new session; for a rotation
    that is the same commit as the consumed predecessor, which already
    points at `session_id`, the id the new session gets.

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
    """Rotate a refresh token. PostgreSQL is the only gate (atomic UPDATE).

    Detects token reuse and revokes the whole family. One exception: the
    most recently rotated token of a family, presented again within
    `REFRESH_TOKEN_REUSE_INTERVAL_SECONDS` of its rotation while its
    successor is still unused, gets a new pair once (a refresh answer lost
    in transit). See `_tolerate_reuse`.

    The rotation runs under the per-user lock (`crud.lock_user`): a
    revocation of this user (logout-all, password reset or change, admin
    lock) waits until the successor session is committed and then revokes
    it as well. Lock order: users, then sessions.

    Returns:
        The tokens of the successor session.

    Raises:
        InvalidRefreshTokenError: The token is unknown, expired (its family
            ended included), revoked or reused, or the account is inactive
            or admin-locked.
        RateLimitedError: More than 10 refreshes in a minute for the
            token's session family; nothing was changed. Only live tokens
            are counted and refused; a rotated one always gets the reuse
            check.
    """
    token_hash_val = hash_token(raw_token)

    owner = await crud.get_session_owner(db, token_hash_val)
    if owner is None:
        raise InvalidRefreshTokenError()
    owner_id, family_id, live = owner
    # Only a live token is counted. A rotated one must always reach the reuse
    # check below: whoever keeps the family's window full (the thief) must
    # not turn the victim's replay into a 429 that revokes nothing. Counted
    # before the user lock, so a refused refresh takes no lock and rotates
    # nothing; the cookie stays valid.
    if live:
        await hit("auth.refresh.family", "10/minute", key=str(family_id))

    user = await crud.lock_and_get_user(db, owner_id)
    # Only the indefinite (admin) lock ends sessions; a timed lock from
    # failed logins blocks the password login only.
    if user is None or not user.is_active or user.is_admin_locked():
        # The presented session is revoked as "account_disabled", never
        # "rotated", so a retry with the same cookie is a plain 401 and not a
        # reuse signal.
        revoked = await crud.revoke_family(
            db, owner_id, family_id, reason="account_disabled"
        )
        logger.warning(
            "auth.refresh_denied_account_disabled",
            user_id=str(owner_id),
            revoked_sessions=revoked,
        )
        if user is not None and revoked:
            await audit(
                db,
                AuditEventType.SESSION_REVOKED,
                user.id,
                request,
                f"Refresh denied: account inactive or locked, revoked {revoked} "
                "session(s)",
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

    # Same transaction as the rotation: create_session_tokens commits the
    # old and the new session together.
    tokens = await create_session_tokens(
        db,
        user,
        request,
        SessionFamily(family_id, family_expires_at),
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

    Only while the token's successor is unused, so only the most recently
    rotated token of its family qualifies, and only once: the successor is
    revoked as `superseded`, and presenting it, or this token again, is
    reuse. Rotation-based theft detection (RFC 9700 section 4.14.2) is off
    for this one step: a thief who presents the stolen previous token first
    gets the pair, and the real client's next refresh with the superseded
    successor revokes the family. An audit row and a metric record every
    tolerated reuse. The caller holds the user lock; its
    `create_session_tokens` commits the revocation with the new session.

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
        f"Previous refresh token presented again within {seconds} s; "
        f"superseded its successor in family {sess.family_id}",
    )
    return family_expires_at


async def _revoke_reused_family(
    db: AsyncSession, sess: Session, request: Request | None
) -> NoReturn:
    """Handle a rotated refresh token presented again: revoke its family.

    A rotated token in use is a theft signal (RFC 9700 section 4.14.2), on
    refresh and on logout alike.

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
        f"Token reuse detected, revoked {revoked} session(s) "
        f"in family {sess.family_id}",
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
    """Revoke the session of a refresh token (logout).

    Only an active session is revoked, under the user lock, so the reason
    of a revoked one survives. Logging out a session that is revoked
    already is a no-op, except for a rotated token: that is reuse, handled
    like a refresh with it.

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
        "Logout",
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
        f"Logout all, revoked {revoked} session(s)",
    )
    await db.commit()
    logger.info("auth.logout_all", user_id=str(user_id), revoked_sessions=revoked)
    return revoked
