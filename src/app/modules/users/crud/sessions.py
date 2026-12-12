"""Sessions (refresh tokens); PostgreSQL is their single source of truth."""

import uuid
from datetime import datetime, timedelta
from typing import NamedTuple

from sqlalchemy import Row, and_, delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.modules.users.crud.login_state import lock_user
from app.modules.users.models import Session


async def create_session(db: AsyncSession, session: Session) -> Session:
    """Add a refresh-token session to the session."""
    db.add(session)
    return session


class RotatedFamily(NamedTuple):
    """What a rotation copies from the consumed session to its successor."""

    expires_at: datetime
    amr: list[str]


def _rotated_family(
    row: Row[datetime, list[str]] | None,
) -> RotatedFamily | None:
    return RotatedFamily(row[0], list(row[1])) if row is not None else None


class SessionOwner(NamedTuple):
    """Owner and family of a session, and whether the rotation gate would pass."""

    user_id: uuid.UUID
    family_id: uuid.UUID
    live: bool


async def get_session_owner(db: AsyncSession, token_hash: str) -> SessionOwner | None:
    """Return the owner and family of a session (any state) without locking.

    `live` uses the gate's predicate; see
    `documentation/authentication.md#refresh-rotation`.
    """
    live = and_(
        Session.is_revoked.is_(False),
        Session.expires_at > func.statement_timestamp(),
    )
    result = await db.execute(
        select(Session.user_id, Session.family_id, live).where(
            Session.token_hash == token_hash
        )
    )
    row = result.first()
    if row is None:
        return None
    return SessionOwner(row[0], row[1], bool(row[2]))


async def get_session_by_token_hash(
    db: AsyncSession, token_hash: str
) -> Session | None:
    """Return the session of a token hash in any state, or None."""
    result = await db.execute(select(Session).where(Session.token_hash == token_hash))
    return result.scalars().first()


async def rotate_session(
    db: AsyncSession, token_hash: str, successor_id: uuid.UUID
) -> RotatedFamily | None:
    """Consume a refresh token atomically: the single gate for rotation.

    The caller holds the user lock and writes the successor in the same
    transaction; see `documentation/authentication.md#refresh-rotation`.

    Args:
        db: The caller's session.
        token_hash: Hash of the presented refresh token.
        successor_id: The id the caller gives the new session.

    Returns:
        The family's end and `amr`, or None if the token is unknown, revoked
        or expired.
    """
    result = await db.execute(
        update(Session)
        .where(
            Session.token_hash == token_hash,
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
        .returning(Session.family_expires_at, Session.amr)
    )
    return _rotated_family(result.first())


async def supersede_successor(
    db: AsyncSession,
    rotated_id: uuid.UUID,
    successor_id: uuid.UUID,
    interval: timedelta,
) -> RotatedFamily | None:
    """Revoke the live successor of a rotated token: the reuse-interval gate.

    The caller holds the user lock and writes the new session in the same
    transaction; see `documentation/authentication.md#reuse-interval`.

    Args:
        db: The caller's session.
        rotated_id: The rotated session that was presented again.
        successor_id: The id the caller gives the new session.
        interval: How long after its rotation a token is tolerated.

    Returns:
        The family's end and `amr`, or None if the reuse is not tolerated.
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
        .returning(Session.family_expires_at, Session.amr)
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
) -> int:
    """Revoke the active sessions of a rotation family; takes the user lock first.

    Returns:
        The number of revoked sessions.
    """
    await lock_user(db, user_id)
    result = await db.execute(
        update(Session)
        .where(
            Session.user_id == user_id,
            Session.family_id == family_id,
            Session.is_revoked.is_(False),
        )
        .values(is_revoked=True, revoke_reason=reason, revoked_at=func.now())
        .returning(Session.id)
    )
    return len(result.all())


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
