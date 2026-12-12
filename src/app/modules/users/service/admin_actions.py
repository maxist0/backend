"""Admin panel actions: one audited transaction per user or session.

The audit events name the actor type `admin` only: the panel has one shared
login until the admin session of roadmap M2.6.
"""

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.core import Actor, ActorType, get_logger, publish, revoke_all_platform_roles
from app.modules.users import crud
from app.modules.users.models import EmailTokenPurpose, User
from app.modules.users.service._shared import (
    MFA_DISABLED,
    AuditEventType,
    audit,
)

logger = get_logger(__name__)


# Revoke reason stored on the platform role assignments of `admin_remove_mfa`.
MFA_REMOVED_BY_ADMIN = "mfa_removed_by_admin"


async def _lock_user_or_skip(db: AsyncSession, user_id: uuid.UUID) -> User | None:
    """Take the user row lock for an admin action; None if the user is gone.

    A missing user ends the (empty) transaction, so the caller can return.
    """
    user = await crud.lock_and_get_user(db, user_id)
    if user is None:
        await db.rollback()
    return user


async def admin_lock_user(
    db: AsyncSession, user_id: uuid.UUID, *, ip_address: str | None = None
) -> bool:
    """Lock an account indefinitely and end all its sessions and email tokens.

    Args:
        db: Session for this user's transaction; committed or rolled back here.
        user_id: The account to lock.
        ip_address: Client IP of the admin's request, for the audit event.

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
        details={"reason": "admin", "revoked_sessions": revoked},
        actor=ActorType.ADMIN,
        ip_address=ip_address,
    )
    await db.commit()
    logger.info("admin.user_locked", user_id=str(user_id))
    return True


async def admin_unlock_user(
    db: AsyncSession, user_id: uuid.UUID, *, ip_address: str | None = None
) -> bool:
    """Lift any lock and reset the failed-login counter.

    Args:
        db: Session for this user's transaction; committed or rolled back here.
        user_id: The account to unlock.
        ip_address: Client IP of the admin's request, for the audit event.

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
        details={"reason": "admin"},
        actor=ActorType.ADMIN,
        ip_address=ip_address,
    )
    await db.commit()
    logger.info("admin.user_unlocked", user_id=str(user_id))
    return True


async def admin_deactivate_user(
    db: AsyncSession, user_id: uuid.UUID, *, ip_address: str | None = None
) -> bool:
    """Deactivate an account and end all its sessions and email tokens.

    Args:
        db: Session for this user's transaction; committed or rolled back here.
        user_id: The account to deactivate.
        ip_address: Client IP of the admin's request, for the audit event.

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
        details={"revoked_sessions": revoked},
        actor=ActorType.ADMIN,
        ip_address=ip_address,
    )
    await db.commit()
    logger.info("admin.user_deactivated", user_id=str(user_id))
    return True


async def admin_reactivate_user(
    db: AsyncSession, user_id: uuid.UUID, *, ip_address: str | None = None
) -> bool:
    """Reactivate a deactivated account. A lock, if any, stays.

    Args:
        db: Session for this user's transaction; committed or rolled back here.
        user_id: The account to reactivate.
        ip_address: Client IP of the admin's request, for the audit event.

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
        actor=ActorType.ADMIN,
        ip_address=ip_address,
    )
    await db.commit()
    logger.info("admin.user_reactivated", user_id=str(user_id))
    return True


async def admin_force_password_change(
    db: AsyncSession, user_id: uuid.UUID, *, ip_address: str | None = None
) -> bool:
    """Force a password change: the account becomes a restricted session.

    See `documentation/authentication.md#forced-password-change`.

    Args:
        db: Session for this user's transaction; committed or rolled back here.
        user_id: The account whose password must change.
        ip_address: Client IP of the admin's request, for the audit event.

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
        actor=ActorType.ADMIN,
        ip_address=ip_address,
    )
    await db.commit()
    logger.info("admin.password_change_forced", user_id=str(user_id))
    return True


async def admin_verify_email(
    db: AsyncSession, user_id: uuid.UUID, *, ip_address: str | None = None
) -> bool:
    """Mark the account's current email address as verified.

    Open verification tokens are closed; their mails would be pointless.

    Args:
        db: Session for this user's transaction; committed or rolled back here.
        user_id: The account whose address is confirmed.
        ip_address: Client IP of the admin's request, for the audit event.

    Returns:
        False if the user does not exist or is verified already (nothing
        changed), otherwise True.
    """
    # email_tokens before users (lock order).
    await crud.invalidate_tokens_for_user_purpose(
        db, user_id, EmailTokenPurpose.VERIFY_EMAIL
    )
    user = await _lock_user_or_skip(db, user_id)
    if user is None:
        return False
    if user.is_email_verified:
        await db.rollback()
        return False
    user.is_email_verified = True
    await audit(
        db,
        AuditEventType.EMAIL_VERIFIED,
        user_id,
        details={"reason": "admin"},
        actor=ActorType.ADMIN,
        ip_address=ip_address,
    )
    await db.commit()
    logger.info("admin.email_verified", user_id=str(user_id))
    return True


async def admin_remove_mfa(
    db: AsyncSession, user_id: uuid.UUID, *, ip_address: str | None = None
) -> bool:
    """Remove every MFA method and recovery code of an account.

    For a user who lost the authenticator and the recovery codes. Ends all
    sessions, since they may belong to whoever holds the lost device, and
    revokes the account's platform roles, which need a second factor.

    Args:
        db: Session for this user's transaction; committed or rolled back here.
        user_id: The account whose MFA methods are removed.
        ip_address: Client IP of the admin's request, for the audit event.

    Returns:
        False if the user does not exist or has no MFA method (nothing
        changed), otherwise True.
    """
    if await _lock_user_or_skip(db, user_id) is None:
        return False
    # Lock order: sessions before mfa_methods and mfa_recovery_codes.
    revoked = await crud.revoke_user_sessions(db, user_id, reason="admin_mfa_removed")
    removed = await crud.delete_mfa_methods(db, user_id)
    await crud.delete_recovery_codes(db, user_id)
    if removed == 0:
        await db.rollback()
        return False
    revoked_roles = await revoke_all_platform_roles(
        db,
        user_id,
        actor=Actor(ActorType.ADMIN),
        reason=MFA_REMOVED_BY_ADMIN,
        ip_address=ip_address,
    )
    await audit(
        db,
        AuditEventType.MFA_DISABLED,
        user_id,
        details={
            "reason": "admin",
            "removed_methods": removed,
            "revoked_sessions": revoked,
            "revoked_platform_roles": revoked_roles,
        },
        actor=ActorType.ADMIN,
        ip_address=ip_address,
    )
    await publish(db, MFA_DISABLED, user_id=str(user_id))
    await db.commit()
    logger.info("admin.mfa_removed", user_id=str(user_id))
    return True


async def admin_revoke_session(
    db: AsyncSession, session_id: uuid.UUID, *, ip_address: str | None = None
) -> bool:
    """Revoke one refresh session (reason `admin`) under its owner's user lock.

    A session rotated meanwhile keeps its active successor; see
    `documentation/authentication.md#refresh-rotation`.

    Args:
        db: Session for this transaction; committed or rolled back here.
        session_id: The session to revoke.
        ip_address: Client IP of the admin's request, for the audit event.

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
        details={"reason": "admin", "session_id": str(session_id)},
        actor=ActorType.ADMIN,
        ip_address=ip_address,
    )
    await db.commit()
    logger.info("admin.session_revoked", user_id=str(user_id))
    return True
