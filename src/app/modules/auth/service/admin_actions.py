"""Admin panel actions: one audited transaction per user or session."""

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.core import get_logger
from app.modules.auth import crud
from app.modules.auth.models import AuditEventType
from app.modules.auth.service._shared import audit
from app.modules.users import User

logger = get_logger(__name__)


async def _lock_user_or_skip(db: AsyncSession, user_id: uuid.UUID) -> User | None:
    """Take the user row lock for an admin action; None if the user is gone.

    A missing user ends the (empty) transaction, so the caller can return.
    """
    user = await crud.lock_and_get_user(db, user_id)
    if user is None:
        await db.rollback()
    return user


async def admin_lock_user(
    db: AsyncSession,
    user_id: uuid.UUID,
    *,
    actor: str,
    ip_address: str | None = None,
) -> bool:
    """Lock an account indefinitely and end all its sessions and email tokens.

    The indefinite lock (`locked_until` NULL) also rejects the user's access
    tokens and refresh, unlike a timed lock from failed logins. A pending
    email change or verification is cancelled. One transaction, lock order
    email_tokens -> users -> sessions.

    Args:
        db: Session for this user's transaction; committed or rolled back here.
        user_id: The account to lock.
        actor: Username of the acting admin, recorded in the audit detail.
        ip_address: Client IP of the admin's request, for the audit row.

    Returns:
        False if the user does not exist (nothing changed), otherwise True.
    """
    await crud.invalidate_open_email_tokens(db, user_id)
    user = await _lock_user_or_skip(db, user_id)
    if user is None:
        return False
    user.is_locked = True
    user.locked_until = None
    revoked = await crud.revoke_user_sessions(db, user_id, reason="admin_lock")
    await audit(
        db,
        AuditEventType.ACCOUNT_LOCKED,
        user_id,
        detail=f"Locked by admin {actor}, revoked {revoked} session(s)",
        ip_address=ip_address,
    )
    await db.commit()
    logger.info("admin.user_locked", user_id=str(user_id))
    return True


async def admin_unlock_user(
    db: AsyncSession,
    user_id: uuid.UUID,
    *,
    actor: str,
    ip_address: str | None = None,
) -> bool:
    """Lift any lock and reset the failed-login counter.

    Args:
        db: Session for this user's transaction; committed or rolled back here.
        user_id: The account to unlock.
        actor: Username of the acting admin, recorded in the audit detail.
        ip_address: Client IP of the admin's request, for the audit row.

    Returns:
        False if the user does not exist (nothing changed), otherwise True.
    """
    user = await _lock_user_or_skip(db, user_id)
    if user is None:
        return False
    user.is_locked = False
    user.locked_until = None
    user.failed_login_attempts = 0
    await audit(
        db,
        AuditEventType.ACCOUNT_UNLOCKED,
        user_id,
        detail=f"Unlocked by admin {actor}",
        ip_address=ip_address,
    )
    await db.commit()
    logger.info("admin.user_unlocked", user_id=str(user_id))
    return True


async def admin_deactivate_user(
    db: AsyncSession,
    user_id: uuid.UUID,
    *,
    actor: str,
    ip_address: str | None = None,
) -> bool:
    """Deactivate an account and end all its sessions and email tokens.

    An inactive account cannot log in, and its access tokens and refresh
    are rejected. A pending email change or verification is cancelled. One
    transaction, lock order email_tokens -> users -> sessions.

    Args:
        db: Session for this user's transaction; committed or rolled back here.
        user_id: The account to deactivate.
        actor: Username of the acting admin, recorded in the audit detail.
        ip_address: Client IP of the admin's request, for the audit row.

    Returns:
        False if the user does not exist (nothing changed), otherwise True.
    """
    await crud.invalidate_open_email_tokens(db, user_id)
    user = await _lock_user_or_skip(db, user_id)
    if user is None:
        return False
    user.is_active = False
    revoked = await crud.revoke_user_sessions(db, user_id, reason="admin_deactivate")
    await audit(
        db,
        AuditEventType.ACCOUNT_DEACTIVATED,
        user_id,
        detail=f"Deactivated by admin {actor}, revoked {revoked} session(s)",
        ip_address=ip_address,
    )
    await db.commit()
    logger.info("admin.user_deactivated", user_id=str(user_id))
    return True


async def admin_reactivate_user(
    db: AsyncSession,
    user_id: uuid.UUID,
    *,
    actor: str,
    ip_address: str | None = None,
) -> bool:
    """Reactivate a deactivated account. A lock, if any, stays.

    Args:
        db: Session for this user's transaction; committed or rolled back here.
        user_id: The account to reactivate.
        actor: Username of the acting admin, recorded in the audit detail.
        ip_address: Client IP of the admin's request, for the audit row.

    Returns:
        False if the user does not exist (nothing changed), otherwise True.
    """
    user = await _lock_user_or_skip(db, user_id)
    if user is None:
        return False
    user.is_active = True
    await audit(
        db,
        AuditEventType.ACCOUNT_REACTIVATED,
        user_id,
        detail=f"Reactivated by admin {actor}",
        ip_address=ip_address,
    )
    await db.commit()
    logger.info("admin.user_reactivated", user_id=str(user_id))
    return True


async def admin_force_password_change(
    db: AsyncSession,
    user_id: uuid.UUID,
    *,
    actor: str,
    ip_address: str | None = None,
) -> bool:
    """Force a password change: the account becomes a restricted session.

    Sets `users.password_change_required`. From the next request on,
    `CurrentUser` answers 403 `password_change_required` everywhere except
    on the profile, the password change and the logouts; login and refresh
    still work. A password change or reset clears it. Sessions stay.

    Args:
        db: Session for this user's transaction; committed or rolled back here.
        user_id: The account whose password must change.
        actor: Username of the acting admin, recorded in the audit detail.
        ip_address: Client IP of the admin's request, for the audit row.

    Returns:
        False if the user or its password credential does not exist
        (nothing changed), otherwise True.
    """
    if await _lock_user_or_skip(db, user_id) is None:
        return False
    if not await crud.require_password_change(db, user_id):
        await db.rollback()
        return False
    await audit(
        db,
        AuditEventType.PASSWORD_CHANGE_FORCED,
        user_id,
        detail=f"Password change forced by admin {actor}",
        ip_address=ip_address,
    )
    await db.commit()
    logger.info("admin.password_change_forced", user_id=str(user_id))
    return True


async def admin_revoke_session(
    db: AsyncSession,
    session_id: uuid.UUID,
    *,
    actor: str,
    ip_address: str | None = None,
) -> bool:
    """Revoke one refresh session (reason `admin`) and audit it.

    Takes the owner's user lock first (lock order users -> sessions), so a
    rotation of this session in flight commits before. If it did, the
    session is already revoked as `rotated` and its successor stays active;
    the admin then revokes the successor or locks the user.

    Args:
        db: Session for this transaction; committed or rolled back here.
        session_id: The session to revoke.
        actor: Username of the acting admin, recorded in the audit detail.
        ip_address: Client IP of the admin's request, for the audit row.

    Returns:
        False if the session does not exist or was already revoked (nothing
        changed), otherwise True.
    """
    user_id = await crud.get_session_user_id(db, session_id)
    if user_id is None:
        await db.rollback()
        return False
    await crud.lock_user(db, user_id)
    if not await crud.revoke_active_session(db, session_id, reason="admin"):
        await db.rollback()
        return False
    await audit(
        db,
        AuditEventType.SESSION_REVOKED,
        user_id,
        detail=f"Session {session_id} revoked by admin {actor}",
        ip_address=ip_address,
    )
    await db.commit()
    logger.info("admin.session_revoked", user_id=str(user_id))
    return True
