"""Lockout counters and the per-user lock on `users`."""

import uuid
from datetime import datetime, timedelta

from sqlalchemy import and_, case, func, not_, null, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import utcnow
from app.modules.users import User


async def lock_user(db: AsyncSession, user_id: uuid.UUID) -> None:
    """Take the per-user lock that serialises session rotation and revocation.

    `SELECT ... FOR NO KEY UPDATE` on the user row, held until the caller's
    transaction ends. Every transaction that rotates or revokes refresh
    sessions takes it BEFORE it touches `sessions`, so they queue per user,
    and the next statement after the wait sees what the previous holder
    committed (READ COMMITTED takes a new snapshot per statement).

    Lock order everywhere: `email_tokens` -> `users` -> `sessions` ->
    `password_credentials`.
    `NO KEY UPDATE` (not `UPDATE`) leaves the `KEY SHARE` locks of
    foreign-key checks free: inserts into sessions or auth_audit_log for
    this user do not wait. No-op for an unknown user.
    """
    await db.execute(
        select(User.id).where(User.id == user_id).with_for_update(key_share=True)
    )


async def lock_and_get_user(db: AsyncSession, user_id: uuid.UUID) -> User | None:
    """`lock_user` that also returns the current row (fresh, not cached).

    `populate_existing` overwrites an instance already in the session's
    identity map with the values read under the lock.
    """
    result = await db.execute(
        select(User)
        .where(User.id == user_id)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    )
    return result.scalars().first()


async def get_lock_state(
    db: AsyncSession, user_id: uuid.UUID
) -> tuple[bool, datetime | None] | None:
    """Read `(is_locked, locked_until)` from the database.

    Bypasses the identity map: a cached `User` would show the state of the
    first read.
    """
    result = await db.execute(
        select(User.is_locked, User.locked_until).where(User.id == user_id)
    )
    row = result.first()
    if row is None:
        return None
    return row[0], row[1]


async def record_successful_login(
    db: AsyncSession, user_id: uuid.UUID, password_changed_at: datetime | None
) -> datetime | None:
    """Reset the failure counter, unless locked or the password changed.

    One conditional `UPDATE ... RETURNING`: a lock committed by a parallel
    wrong guess after this request checked the lock still wins, and so does
    a password change or reset committed after this request read the hash
    it verified (`password_changed_at` is the value read with that hash).
    Under READ COMMITTED a row changed by a concurrent transaction is
    re-checked against the condition before it is updated. An expired
    timed lock is cleared. Returns the new `last_login_at`, or None when
    the account is locked, its password changed meanwhile, or it is gone.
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
    """Reset the failure counter after a correct password, unless locked.

    The conditional `UPDATE` of `record_successful_login` without
    `last_login_at`: a lock committed meanwhile wins, an expired timed lock
    is cleared. Returns False when the account is locked (or gone).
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
    """Lift a timed lock that has run out, and reset the failure counter.

    Conditional on the stored lock still being expired, so a lock committed
    after the caller's check is never erased. Expiry is judged on the
    application clock, like `User.is_lock_active`. Returns True if this
    call lifted the lock.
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


async def register_failed_login(
    db: AsyncSession, user_id: uuid.UUID, max_attempts: int, lock_seconds: int
) -> tuple[int, bool, datetime | None] | None:
    """Count a failed login atomically and lock the account at the threshold.

    One `UPDATE ... RETURNING`: the increment happens in the database, so
    parallel failures cannot overwrite each other (no lost update). A timed
    lock (`locked_until`) is only set when the account is not locked yet,
    so an indefinite admin lock (`locked_until IS NULL`) is never weakened.

    An expired timed lock counts as no lock, and the failure is the first of
    a new series: only a successful login clears an expired lock, so without
    this, wrong password confirmations after a lock ran out would count on
    past the threshold with the old `locked_until` and never lock again.
    The request whose failure reaches `max_attempts` is still exactly one.

    Returns `(failed_login_attempts, is_locked, locked_until)` or None if
    the user does not exist.
    """
    # All SET expressions read the row as it was before this UPDATE.
    lock_expired = and_(
        User.is_locked.is_(True),
        User.locked_until.is_not(None),
        User.locked_until <= func.now(),
    )
    attempts = case((lock_expired, 1), else_=User.failed_login_attempts + 1)
    reaches_threshold = attempts >= max_attempts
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
                    func.now() + timedelta(seconds=lock_seconds),
                ),
                (lock_expired, null()),
                else_=User.locked_until,
            ),
            updated_at=func.now(),
        )
        .returning(User.failed_login_attempts, User.is_locked, User.locked_until)
    )
    row = result.first()
    if row is None:
        return None
    return row[0], row[1], row[2]
