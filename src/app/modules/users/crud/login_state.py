"""Lockout counters and the per-user lock on `users`."""

import uuid
from datetime import datetime, timedelta
from typing import NamedTuple

from sqlalchemy import and_, case, func, not_, null, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import utcnow
from app.modules.users.models import User


class LockState(NamedTuple):
    """The lock columns of a user, read fresh from the database."""

    is_locked: bool
    locked_until: datetime | None


class FailedLogin(NamedTuple):
    """The failure counter and the lock after one failed password."""

    attempts: int
    is_locked: bool
    locked_until: datetime | None
    # This failure set the timed lock; exactly one failure per lock does.
    lock_set: bool = False


async def lock_user(db: AsyncSession, user_id: uuid.UUID) -> None:
    """Take the per-user row lock until the transaction ends; no-op if unknown.

    See `documentation/authentication.md#serialisation`.
    """
    await db.execute(
        select(User.id).where(User.id == user_id).with_for_update(key_share=True)
    )


async def lock_and_get_user(db: AsyncSession, user_id: uuid.UUID) -> User | None:
    """`lock_user` that also returns the row as read under the lock."""
    # `populate_existing`: overwrite a cached instance with the locked read.
    result = await db.execute(
        select(User)
        .where(User.id == user_id)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    )
    return result.scalars().first()


async def get_lock_state(db: AsyncSession, user_id: uuid.UUID) -> LockState | None:
    """Read the lock columns, bypassing a cached `User`; None if unknown."""
    result = await db.execute(
        select(User.is_locked, User.locked_until).where(User.id == user_id)
    )
    row = result.first()
    if row is None:
        return None
    return LockState(row[0], row[1])


async def record_successful_login(
    db: AsyncSession, user_id: uuid.UUID, password_changed_at: datetime | None
) -> datetime | None:
    """Reset the failure counter, unless locked or the password changed.

    One conditional `UPDATE ... RETURNING`; an expired timed lock is cleared.
    See `documentation/authentication.md#serialisation`.

    Args:
        db: The caller's session.
        user_id: The user who logs in.
        password_changed_at: The credential version read with the verified hash.

    Returns:
        The new `last_login_at`, or None when the account is locked, its
        password changed meanwhile, or it is gone.
    """
    lock_active = and_(
        User.is_locked.is_(True),
        or_(User.locked_until.is_(None), User.locked_until > func.now()),
    )
    result = await db.execute(
        update(User)
        .where(
            User.id == user_id,
            not_(lock_active),
            User.password_changed_at.is_not_distinct_from(password_changed_at),
        )
        .values(
            failed_login_attempts=0,
            is_locked=False,
            locked_until=None,
            last_login_at=func.now(),
            updated_at=func.now(),
        )
        .returning(User.last_login_at)
        .execution_options(synchronize_session=False)
    )
    row = result.first()
    return row[0] if row is not None else None


async def reset_failed_logins(db: AsyncSession, user_id: uuid.UUID) -> bool:
    """Reset the failure counter unless locked; False when locked or gone.

    `record_successful_login` without `last_login_at`.
    """
    lock_active = and_(
        User.is_locked.is_(True),
        or_(User.locked_until.is_(None), User.locked_until > func.now()),
    )
    result = await db.execute(
        update(User)
        .where(User.id == user_id, not_(lock_active))
        .values(
            failed_login_attempts=0,
            is_locked=False,
            locked_until=None,
            updated_at=func.now(),
        )
        .returning(User.id)
        .execution_options(synchronize_session=False)
    )
    return result.first() is not None


async def clear_expired_lock(db: AsyncSession, user_id: uuid.UUID) -> bool:
    """Lift a timed lock that is still expired; True if this call lifted it.

    Judged on the application clock, like `User.is_lock_active`.
    """
    result = await db.execute(
        update(User)
        .where(
            User.id == user_id,
            User.is_locked.is_(True),
            User.locked_until.is_not(None),
            User.locked_until <= utcnow(),
        )
        .values(
            failed_login_attempts=0,
            is_locked=False,
            locked_until=None,
            updated_at=func.now(),
        )
        .returning(User.id)
        .execution_options(synchronize_session=False)
    )
    return result.first() is not None


async def mark_lock_notice_sent(db: AsyncSession, user_id: uuid.UUID) -> None:
    """Record that the account-locked mail went out now; it throttles the next."""
    await db.execute(
        update(User)
        .where(User.id == user_id)
        .values(lock_notice_sent_at=func.now(), updated_at=func.now())
        .execution_options(synchronize_session=False)
    )


async def register_failed_login(
    db: AsyncSession, user_id: uuid.UUID, max_attempts: int, lock_seconds: int
) -> FailedLogin | None:
    """Count a failed password atomically and lock the account at the threshold.

    See `documentation/authentication.md#counting-failures`.

    Args:
        db: The caller's session.
        user_id: The user whose password was wrong.
        max_attempts: Failures that set the timed lock.
        lock_seconds: Duration of the timed lock.

    Returns:
        The counter and lock after this failure, or None if the user is gone.
    """
    # All SET expressions read the row as it was before this UPDATE.
    lock_expired = and_(
        User.is_locked.is_(True),
        User.locked_until.is_not(None),
        User.locked_until <= func.now(),
    )
    attempts = case((lock_expired, 1), else_=User.failed_login_attempts + 1)
    reaches_threshold = attempts >= max_attempts
    new_lock_until = func.now() + timedelta(seconds=lock_seconds)
    result = await db.execute(
        update(User)
        .where(User.id == user_id)
        .values(
            failed_login_attempts=attempts,
            is_locked=case(
                (reaches_threshold, True),
                (lock_expired, False),
                else_=User.is_locked,
            ),
            locked_until=case(
                (
                    and_(
                        reaches_threshold,
                        or_(User.is_locked.is_(False), lock_expired),
                    ),
                    new_lock_until,
                ),
                (lock_expired, null()),
                else_=User.locked_until,
            ),
            updated_at=func.now(),
        )
        .returning(
            User.failed_login_attempts,
            User.is_locked,
            User.locked_until,
            # RETURNING reads the new row; `now()` is fixed per transaction,
            # so only the lock this UPDATE set equals it. Compared to the
            # count instead, a threshold lowered at runtime would hide the lock.
            func.coalesce(User.locked_until == new_lock_until, False),
        )
    )
    row = result.first()
    if row is None:
        return None
    return FailedLogin(row[0], row[1], row[2], bool(row[3]))
