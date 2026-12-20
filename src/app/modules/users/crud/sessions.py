"""Sessions (refresh tokens); PostgreSQL is their single source of truth."""

import uuid
from collections.abc import Collection
from datetime import datetime, timedelta
from typing import NamedTuple

from sqlalchemy import Row, and_, delete, false, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.core import Pagination, paginate
from app.modules.users.crud.login_state import lock_user
from app.modules.users.models import Session, SessionAudience


async def create_session(db: AsyncSession, session: Session) -> Session:
    """Add a refresh-token session to the session."""
    db.add(session)
    return session


class RotatedFamily(NamedTuple):
    """What a rotation copies from the consumed session to its successor."""

    expires_at: datetime
    amr: list[str]
    auth_time: datetime


def _rotated_family(
    row: Row[datetime, list[str], datetime] | None,
) -> RotatedFamily | None:
    return RotatedFamily(row[0], list(row[1]), row[2]) if row is not None else None


class SessionOwner(NamedTuple):
    """Owner and family of a session, and whether the rotation gate would pass."""

    user_id: uuid.UUID
    family_id: uuid.UUID
    live: bool


async def get_session_owner(
    db: AsyncSession, token_hash: str, audience: SessionAudience
) -> SessionOwner | None:
    """Return the owner and family of a session (any state) without locking.

    Only a session of `audience`: a refresh token of the other sign-in is
    unknown here. `live` uses the gate's predicate; see
    `documentation/authentication.md#refresh-rotation`.
    """
    live = and_(
        Session.is_revoked.is_(False),
        Session.expires_at > func.statement_timestamp(),
    )
    result = await db.execute(
        select(Session.user_id, Session.family_id, live).where(
            Session.token_hash == token_hash, Session.audience == audience
        )
    )
    row = result.first()
    if row is None:
        return None
    return SessionOwner(row[0], row[1], bool(row[2]))


async def get_session_by_token_hash(
    db: AsyncSession, token_hash: str, audience: SessionAudience
) -> Session | None:
    """Return the session of a token hash and `audience` in any state, or None."""
    result = await db.execute(
        select(Session).where(
            Session.token_hash == token_hash, Session.audience == audience
        )
    )
    return result.scalars().first()


async def rotate_session(
    db: AsyncSession,
    token_hash: str,
    successor_id: uuid.UUID,
    audience: SessionAudience,
) -> RotatedFamily | None:
    """Consume a refresh token atomically: the single gate for rotation.

    The caller holds the user lock and writes the successor in the same
    transaction; see `documentation/authentication.md#refresh-rotation`.

    Args:
        db: The caller's session.
        token_hash: Hash of the presented refresh token.
        successor_id: The id the caller gives the new session.
        audience: The sign-in of the refresh route; a token of the other
            one is not consumed.

    Returns:
        The family's end, `amr` and `auth_time`, or None if the token is
        unknown (of the other audience included), revoked or expired.
    """
    result = await db.execute(
        update(Session)
        .where(
            Session.token_hash == token_hash,
            Session.audience == audience,
            Session.is_revoked.is_(False),
            Session.expires_at > func.statement_timestamp(),
        )
        .values(
            is_revoked=True,
            revoke_reason="rotated",
            revoked_at=func.statement_timestamp(),
            replaced_by_id=successor_id,
            ip_address=None,
            user_agent=None,
            device_id=None,
            device_name=None,
        )
        .returning(Session.family_expires_at, Session.amr, Session.auth_time)
    )
    return _rotated_family(result.first())


async def supersede_successor(
    db: AsyncSession,
    rotated_id: uuid.UUID,
    successor_id: uuid.UUID,
    interval: timedelta,
    audience: SessionAudience,
) -> RotatedFamily | None:
    """Revoke the live successor of a rotated token: the reuse-interval gate.

    The caller holds the user lock and writes the new session in the same
    transaction; see `documentation/authentication.md#reuse-interval`.

    Args:
        db: The caller's session.
        rotated_id: The rotated session that was presented again.
        successor_id: The id the caller gives the new session.
        interval: How long after its rotation a token is tolerated.
        audience: The sign-in of the refresh route.

    Returns:
        The family's end, `amr` and `auth_time`, or None if the reuse is not
        tolerated.
    """
    rotated = aliased(Session)
    points_here = (
        select(rotated.id)
        .where(
            rotated.id == rotated_id,
            rotated.revoke_reason == "rotated",
            rotated.replaced_by_id == Session.id,
            rotated.revoked_at > func.statement_timestamp() - interval,
        )
        .exists()
    )
    result = await db.execute(
        update(Session)
        .where(
            points_here,
            Session.audience == audience,
            Session.is_revoked.is_(False),
            Session.expires_at > func.statement_timestamp(),
        )
        .values(
            is_revoked=True,
            revoke_reason="superseded",
            revoked_at=func.statement_timestamp(),
            replaced_by_id=successor_id,
            ip_address=None,
            user_agent=None,
            device_id=None,
            device_name=None,
        )
        .returning(Session.family_expires_at, Session.amr, Session.auth_time)
        .execution_options(synchronize_session=False)
    )
    return _rotated_family(result.first())


async def is_session_idle(
    db: AsyncSession, token_hash: str, audience: SessionAudience, idle: timedelta
) -> bool:
    """Whether the live session of a token issued no token for `idle`.

    The last issuance is the row's `created_at` (the sign-in or the
    rotation that wrote it) or its `auth_time`, if a step-up renewed that
    later; database clock. A revoked or expired row is not idle: the
    rotation gate refuses it anyway.
    """
    result = await db.execute(
        select(Session.id).where(
            Session.token_hash == token_hash,
            Session.audience == audience,
            Session.is_revoked.is_(False),
            Session.expires_at > func.statement_timestamp(),
            func.greatest(Session.created_at, Session.auth_time)
            <= func.statement_timestamp() - idle,
        )
    )
    return result.first() is not None


async def renew_auth_time(
    db: AsyncSession,
    user_id: uuid.UUID,
    family_id: uuid.UUID,
    audience: SessionAudience,
    auth_time: datetime,
) -> RotatedFamily | None:
    """Set the `auth_time` of a family's live session (a step-up).

    The caller holds the user lock, so no rotation or revocation runs in
    between; only the live row changes, and the next rotation copies it.

    Returns:
        The family's end, `amr` and the new `auth_time`, or None if the
        family has no live session of `audience`.
    """
    result = await db.execute(
        update(Session)
        .where(
            Session.user_id == user_id,
            Session.family_id == family_id,
            Session.audience == audience,
            Session.is_revoked.is_(False),
            Session.expires_at > func.statement_timestamp(),
        )
        .values(auth_time=auth_time)
        .returning(Session.family_expires_at, Session.amr, Session.auth_time)
        .execution_options(synchronize_session=False)
    )
    return _rotated_family(result.first())


async def revoke_user_sessions(
    db: AsyncSession,
    user_id: uuid.UUID,
    reason: str,
    except_family: uuid.UUID | None = None,
) -> int:
    """Revoke the user's active sessions, optionally keeping one family.

    Takes the user lock first; expired sessions stay untouched. See
    `documentation/authentication.md#refresh-rotation`.

    Returns:
        The number of revoked sessions.
    """
    await lock_user(db, user_id)
    conditions = [
        Session.user_id == user_id,
        Session.is_revoked.is_(False),
        Session.expires_at > func.now(),
    ]
    if except_family is not None:
        conditions.append(Session.family_id != except_family)
    result = await db.execute(
        update(Session)
        .where(*conditions)
        .values(is_revoked=True, revoke_reason=reason, revoked_at=func.now())
        .returning(Session.id)
    )
    return len(result.all())


async def get_session_user_id(
    db: AsyncSession, session_id: uuid.UUID
) -> uuid.UUID | None:
    """Return the owner of a session (any state) without locking."""
    result = await db.execute(select(Session.user_id).where(Session.id == session_id))
    return result.scalar_one_or_none()


async def revoke_active_session(
    db: AsyncSession, session_id: uuid.UUID, reason: str
) -> bool:
    """Revoke one session if still active; True if this call revoked it.

    The caller holds the user lock. A revoked session keeps its reason.
    """
    result = await db.execute(
        update(Session)
        .where(Session.id == session_id, Session.is_revoked.is_(False))
        .values(is_revoked=True, revoke_reason=reason, revoked_at=func.now())
        .returning(Session.id)
    )
    return result.first() is not None


async def revoke_family(
    db: AsyncSession,
    user_id: uuid.UUID,
    family_id: uuid.UUID,
    reason: str = "reuse_detected",
    *,
    skip_expired: bool = False,
) -> int:
    """Revoke the active sessions of a rotation family; takes the user lock first.

    Args:
        db: The caller's session.
        user_id: The family's owner; a family of another user is untouched.
        family_id: The rotation family.
        reason: Stored as `revoke_reason`.
        skip_expired: Leave expired sessions untouched, so a family without
            a live session counts 0.

    Returns:
        The number of revoked sessions.
    """
    await lock_user(db, user_id)
    conditions = [
        Session.user_id == user_id,
        Session.family_id == family_id,
        Session.is_revoked.is_(False),
    ]
    if skip_expired:
        conditions.append(Session.expires_at > func.now())
    result = await db.execute(
        update(Session)
        .where(*conditions)
        .values(is_revoked=True, revoke_reason=reason, revoked_at=func.now())
        .returning(Session.id)
    )
    return len(result.all())


async def list_active_session_families(
    db: AsyncSession,
    user_id: uuid.UUID,
    page: Pagination,
    audience: SessionAudience | None,
) -> tuple[list[Session], str | None]:
    """One page of the user's live sessions of `audience` (None: both), newest first.

    A family has at most one live session (rotation revokes the predecessor
    in the same transaction), so this is one row per signed-in device. See
    `documentation/authentication.md#managing-sessions`.
    """
    statement = select(Session).where(
        Session.user_id == user_id,
        # `= false`, not `IS false`: PostgreSQL proves only the former to
        # match the predicate of `ix_sessions_user_id_family_id_active`.
        Session.is_revoked == false(),
        Session.expires_at > func.now(),
    )
    if audience is not None:
        statement = statement.where(Session.audience == audience)
    return await paginate(db, statement, key=Session.family_id, page=page)


async def get_family_sign_in_times(
    db: AsyncSession, user_id: uuid.UUID, family_ids: Collection[uuid.UUID]
) -> dict[uuid.UUID, datetime]:
    """The first session's `created_at` of each family: when its login happened."""
    if not family_ids:
        return {}
    result = await db.execute(
        select(Session.family_id, func.min(Session.created_at))
        .where(Session.user_id == user_id, Session.family_id.in_(family_ids))
        .group_by(Session.family_id)
    )
    return dict(result.all())


async def delete_ended_sessions(
    db: AsyncSession, retention: timedelta, limit: int
) -> int:
    """Delete up to `limit` sessions whose family ended over `retention` ago.

    Skips locked rows and takes no user lock; see
    `documentation/authentication.md#cleanup`.

    Returns:
        The number of deleted sessions.
    """
    cutoff = func.now() - retention
    # GREATEST ignores NULL; the extra condition on its first, NOT NULL
    # argument lets the planner use that column's index.
    batch = (
        select(Session.id)
        .where(
            Session.family_expires_at < cutoff,
            func.greatest(Session.family_expires_at, Session.revoked_at) < cutoff,
        )
        .order_by(Session.family_expires_at)
        .limit(limit)
        .with_for_update(skip_locked=True)
    )
    result = await db.execute(
        delete(Session)
        .where(Session.id.in_(batch.scalar_subquery()))
        .returning(Session.id)
        .execution_options(synchronize_session=False)
    )
    return len(result.all())
