"""Sessions (refresh tokens); PostgreSQL is their single source of truth."""

import uuid
from datetime import datetime, timedelta
from typing import NamedTuple

from sqlalchemy import and_, delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.modules.auth.crud.login_state import lock_user
from app.modules.auth.models import Session


async def create_session(db: AsyncSession, session: Session) -> Session:
    """Add a refresh-token session to the session."""
    db.add(session)
    return session


class SessionOwner(NamedTuple):
    """Owner and family of a session, and whether the rotation gate would pass."""

    user_id: uuid.UUID
    family_id: uuid.UUID
    live: bool


async def get_session_owner(db: AsyncSession, token_hash: str) -> SessionOwner | None:
    """Return the owner and family of a session (any state) without locking.

    Both columns never change, so reading them before the user lock is safe.
    `live` uses the predicate and the database clock of `rotate_session`; it
    can turn false before the gate runs, never true.
    `statement_timestamp()`, not `now()`, here and in the gates: `now()` is
    the start of the transaction, which may lie long before a statement
    that waited on the user lock.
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
) -> datetime | None:
    """Atomically consume a refresh token: the single gate for rotation.

    `UPDATE ... WHERE NOT is_revoked AND expires_at > statement_timestamp()
    RETURNING`: of several concurrent calls with the same token exactly one
    gets a row.
    A session never expires after its family's end (a CHECK constraint), so
    the gate also refuses every token of an ended family. The consumed row
    drops its IP address, user agent and device: it stays only for reuse
    detection, which needs none of them, and the successor carries the
    current values. It points at its successor (`successor_id`, the id the
    caller gives the new session). Returns the family's end
    (`family_expires_at`) or None if the token is unknown, revoked or
    expired.

    The caller holds the user lock (`lock_user`) already and writes the
    successor session in the same transaction, so a revocation or replay
    that queues on the user lock sees the successor.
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
        .returning(Session.family_expires_at)
    )
    return result.scalar_one_or_none()


async def supersede_successor(
    db: AsyncSession,
    rotated_id: uuid.UUID,
    successor_id: uuid.UUID,
    interval: timedelta,
) -> datetime | None:
    """Revoke the live successor of a rotated token: the reuse-interval gate.

    One conditional `UPDATE ... RETURNING`. It revokes the session the
    rotated token `rotated_id` points at, as `superseded`, only if that
    session is still live (so nobody has used it yet) and the rotation lies
    within `interval` on the database clock, like the rotation gate. The
    superseded row points at `successor_id` and drops its client data like
    a rotated one. The window is judged at this statement's time: the
    caller may have waited on the user lock since its transaction began.
    A second use of the same rotated token finds its successor revoked and
    gets None, so a token is tolerated at most once.

    The caller holds the user lock (`lock_user`) and writes the new session
    in the same transaction.

    Returns:
        The family's end, or None if the reuse is not tolerated.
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
        .returning(Session.family_expires_at)
        .execution_options(synchronize_session=False)
    )
    return result.scalar_one_or_none()


async def revoke_user_sessions(
    db: AsyncSession,
    user_id: uuid.UUID,
    reason: str,
    except_family: uuid.UUID | None = None,
) -> int:
    """Revoke every active session of a user, optionally keeping one family.

    Active means not revoked and not expired. An expired session cannot be
    refreshed any more, and leaving it alone keeps its `revoked_at` empty,
    so the cleanup's retention still counts from its family's end. Reuse
    detection is unaffected: it looks only for sessions revoked as
    `rotated`.

    Takes the user lock first, so a refresh rotating a session of this user
    right now finishes before, and its successor is revoked as well.
    Returns the number of revoked sessions.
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
    """Return the owner of a session (any state) without locking.

    `user_id` never changes, so reading it before the user lock is safe.
    """
    result = await db.execute(select(Session.user_id).where(Session.id == session_id))
    return result.scalar_one_or_none()


async def revoke_active_session(
    db: AsyncSession, session_id: uuid.UUID, reason: str
) -> bool:
    """Revoke one session if it is still active.

    A session revoked earlier keeps its original reason and time. The
    caller holds the user lock (`lock_user`). Returns True if the session
    was revoked by this call.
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
    """Revoke all active sessions in a rotation family.

    Takes the user lock first (same order as every other revocation).
    Returns the number of revoked sessions.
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


# PostgreSQL's GREATEST ignores NULL arguments, so these are the latest of
# the row's timestamps: when it (or its family) ended, or a later
# revocation, use or invalidation. The first argument is NOT NULL, so the
# value is never NULL. The extra `... < cutoff` on the first argument is
# implied by it, but lets the planner use that column's index, oldest rows
# first.


async def delete_ended_sessions(
    db: AsyncSession, retention: timedelta, limit: int
) -> int:
    """Delete up to `limit` sessions whose family ended longer than `retention` ago.

    A session is kept until its family has ended (`family_expires_at`) and
    it was last changed (revoked) for `retention`. Until the family ends, a
    successor of a rotated token can still be refreshed, and a rotated
    token that comes back must be found to revoke the family (reuse
    detection); after the end, every token of the family is refused anyway.
    No session expires after its family, so this also covers `expires_at`.

    Rows locked by another transaction (a revocation, a second cleanup run)
    are skipped (`SKIP LOCKED`), so this never waits on a row lock and never
    joins a deadlock. Takes no user lock.

    Returns:
        The number of deleted sessions.
    """
    cutoff = func.now() - retention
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
