"""Admin actions: one audited transaction per user or session.

The audit events carry the actor type `admin` and, through `actor_id`, the
admin who acted. With an `actor_id` (the admin API) every action applies
the guard rules under the user lock (`manage_block`); the sqladmin panel
passes none: it has one shared login until ForwardAuth replaces it (roadmap
M2.6, README known issue 47). See
`documentation/authentication.md#admin-user-management`.

A no-op ends its transaction with a commit, never a rollback: behind
`AdminIdempotent` a rollback would discard the request's key row.
"""

import uuid
from datetime import timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from app.core import (
    Actor,
    ActorType,
    PlatformRole,
    get_logger,
    platform_roles,
    publish,
    revoke_all_platform_roles,
)
from app.modules.users import crud
from app.modules.users.errors import (
    AccountUnavailableError,
    OwnAccountError,
    PlatformAccountProtectedError,
    SessionNotFoundError,
    UserNotFoundError,
)
from app.modules.users.models import EmailTokenPurpose, User
from app.modules.users.schemas import ManageBlock
from app.modules.users.service._shared import (
    MFA_DISABLED,
    AuditEventType,
    audit,
    open_email_token,
    publish_token_email,
)

logger = get_logger(__name__)


# Revoke reason stored on the platform role assignments of `admin_remove_mfa`.
MFA_REMOVED_BY_ADMIN = "mfa_removed_by_admin"
# Lifetime of a reset link an admin sends, as on `POST /auth/password/forgot`.
ADMIN_RESET_TOKEN_LIFETIME = timedelta(hours=1)


async def manage_block(
    db: AsyncSession, actor_id: uuid.UUID, target_id: uuid.UUID
) -> ManageBlock | None:
    """Why the admin `actor_id` may not change `target_id`, or None.

    The guard rules: never the own account; never an account that holds
    `superadmin` (now or scheduled; only the CLI changes those); an account
    with any other platform role (now or scheduled) only by a superadmin.

    Returns:
        `own_account`, `platform_account_protected` or None.
    """
    if actor_id == target_id:
        return "own_account"
    held = await crud.held_or_scheduled_platform_roles(db, target_id)
    if PlatformRole.SUPERADMIN.value in held:
        return "platform_account_protected"
    if held and PlatformRole.SUPERADMIN not in await platform_roles(db, actor_id):
        return "platform_account_protected"
    return None


async def _lock_user_or_skip(
    db: AsyncSession, user_id: uuid.UUID, actor_id: uuid.UUID | None = None
) -> User | None:
    """Take the user row lock for an admin action; None if the user is gone.

    A missing user ends the (empty) transaction, so the caller can return.
    With `actor_id` the guard rules apply under the lock.

    Raises:
        OwnAccountError: The admin acts on their own account.
        PlatformAccountProtectedError: The account is protected.
    """
    user = await crud.lock_and_get_user(db, user_id)
    if user is None:
        await db.commit()
        return None
    if actor_id is not None:
        block = await manage_block(db, actor_id, user_id)
        if block is not None:
            await db.rollback()  # releases the user lock
            logger.info("admin.action_refused", user_id=str(actor_id), reason=block)
            if block == "own_account":
                raise OwnAccountError
            raise PlatformAccountProtectedError
    return user


async def admin_lock_user(
    db: AsyncSession,
    user_id: uuid.UUID,
    *,
    ip_address: str | None = None,
    actor_id: uuid.UUID | None = None,
) -> bool:
    """Lock an account indefinitely and end all its sessions and email tokens.

    Args:
        db: Session for this user's transaction; committed or rolled back here.
        user_id: The account to lock.
        ip_address: Client IP of the admin's request, for the audit event.
        actor_id: The admin's user id; None for the shared sqladmin login.

    Returns:
        False if the user does not exist (nothing changed), otherwise True.
    """
    await crud.invalidate_open_email_tokens(db, user_id)
    user = await _lock_user_or_skip(db, user_id, actor_id)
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
        actor_user_id=actor_id,
        ip_address=ip_address,
    )
    await db.commit()
    logger.info("admin.user_locked", user_id=str(user_id))
    return True


async def admin_unlock_user(
    db: AsyncSession,
    user_id: uuid.UUID,
    *,
    ip_address: str | None = None,
    actor_id: uuid.UUID | None = None,
) -> bool:
    """Lift any lock and reset the failed-login counter.

    Args:
        db: Session for this user's transaction; committed or rolled back here.
        user_id: The account to unlock.
        ip_address: Client IP of the admin's request, for the audit event.
        actor_id: The admin's user id; None for the shared sqladmin login.

    Returns:
        False if the user does not exist (nothing changed), otherwise True.
    """
    user = await _lock_user_or_skip(db, user_id, actor_id)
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
        actor_user_id=actor_id,
        ip_address=ip_address,
    )
    await db.commit()
    logger.info("admin.user_unlocked", user_id=str(user_id))
    return True


async def admin_deactivate_user(
    db: AsyncSession,
    user_id: uuid.UUID,
    *,
    ip_address: str | None = None,
    actor_id: uuid.UUID | None = None,
) -> bool:
    """Deactivate an account and end all its sessions and email tokens.

    Args:
        db: Session for this user's transaction; committed or rolled back here.
        user_id: The account to deactivate.
        ip_address: Client IP of the admin's request, for the audit event.
        actor_id: The admin's user id; None for the shared sqladmin login.

    Returns:
        False if the user does not exist (nothing changed), otherwise True.
    """
    await crud.invalidate_open_email_tokens(db, user_id)
    user = await _lock_user_or_skip(db, user_id, actor_id)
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
        actor_user_id=actor_id,
        ip_address=ip_address,
    )
    await db.commit()
    logger.info("admin.user_deactivated", user_id=str(user_id))
    return True


async def admin_reactivate_user(
    db: AsyncSession,
    user_id: uuid.UUID,
    *,
    ip_address: str | None = None,
    actor_id: uuid.UUID | None = None,
) -> bool:
    """Reactivate a deactivated account. A lock, if any, stays.

    Args:
        db: Session for this user's transaction; committed or rolled back here.
        user_id: The account to reactivate.
        ip_address: Client IP of the admin's request, for the audit event.
        actor_id: The admin's user id; None for the shared sqladmin login.

    Returns:
        False if the user does not exist (nothing changed), otherwise True.
    """
    user = await _lock_user_or_skip(db, user_id, actor_id)
    if user is None:
        return False
    user.is_active = True
    await audit(
        db,
        AuditEventType.ACCOUNT_REACTIVATED,
        user_id,
        actor=ActorType.ADMIN,
        actor_user_id=actor_id,
        ip_address=ip_address,
    )
    await db.commit()
    logger.info("admin.user_reactivated", user_id=str(user_id))
    return True


async def admin_force_password_change(
    db: AsyncSession,
    user_id: uuid.UUID,
    *,
    ip_address: str | None = None,
    actor_id: uuid.UUID | None = None,
) -> bool:
    """Force a password change: the account becomes a restricted session.

    See `documentation/authentication.md#forced-password-change`.

    Args:
        db: Session for this user's transaction; committed or rolled back here.
        user_id: The account whose password must change.
        ip_address: Client IP of the admin's request, for the audit event.
        actor_id: The admin's user id; None for the shared sqladmin login.

    Returns:
        False if the user or its password credential does not exist
        (nothing changed), otherwise True.
    """
    if await _lock_user_or_skip(db, user_id, actor_id) is None:
        return False
    if not await crud.require_password_change(db, user_id):
        await db.commit()
        return False
    await audit(
        db,
        AuditEventType.PASSWORD_CHANGE_FORCED,
        user_id,
        actor=ActorType.ADMIN,
        actor_user_id=actor_id,
        ip_address=ip_address,
    )
    await db.commit()
    logger.info("admin.password_change_forced", user_id=str(user_id))
    return True


async def admin_verify_email(
    db: AsyncSession,
    user_id: uuid.UUID,
    *,
    ip_address: str | None = None,
    actor_id: uuid.UUID | None = None,
) -> bool:
    """Mark the account's current email address as verified.

    Open verification tokens are closed; their mails would be pointless.

    Args:
        db: Session for this user's transaction; committed or rolled back here.
        user_id: The account whose address is confirmed.
        ip_address: Client IP of the admin's request, for the audit event.
        actor_id: The admin's user id; None for the shared sqladmin login.

    Returns:
        False if the user does not exist or is verified already (nothing
        changed), otherwise True.
    """
    # email_tokens before users (lock order).
    await crud.invalidate_tokens_for_user_purpose(
        db, user_id, EmailTokenPurpose.VERIFY_EMAIL
    )
    user = await _lock_user_or_skip(db, user_id, actor_id)
    if user is None:
        return False
    if user.is_email_verified:
        # Keeps the closure of the open verification links: pointless now.
        await db.commit()
        return False
    user.is_email_verified = True
    await audit(
        db,
        AuditEventType.EMAIL_VERIFIED,
        user_id,
        details={"reason": "admin"},
        actor=ActorType.ADMIN,
        actor_user_id=actor_id,
        ip_address=ip_address,
    )
    await db.commit()
    logger.info("admin.email_verified", user_id=str(user_id))
    return True


async def admin_remove_mfa(
    db: AsyncSession,
    user_id: uuid.UUID,
    *,
    ip_address: str | None = None,
    actor_id: uuid.UUID | None = None,
) -> bool:
    """Remove every MFA method and recovery code of an account.

    For a user who lost the authenticator and the recovery codes. Ends all
    sessions, since they may belong to whoever holds the lost device, and
    revokes the account's platform roles, which need a second factor.

    Args:
        db: Session for this user's transaction; committed or rolled back here.
        user_id: The account whose MFA methods are removed.
        ip_address: Client IP of the admin's request, for the audit event.
        actor_id: The admin's user id; None for the shared sqladmin login.

    Returns:
        False if the user does not exist or has no confirmed MFA method
        (nothing changed), otherwise True.
    """
    if await _lock_user_or_skip(db, user_id, actor_id) is None:
        return False
    if not await crud.has_mfa(db, user_id):
        await db.commit()
        return False
    # Lock order: sessions before mfa_methods and mfa_recovery_codes.
    revoked = await crud.revoke_user_sessions(db, user_id, reason="admin_mfa_removed")
    removed = await crud.delete_mfa_methods(db, user_id)
    await crud.delete_recovery_codes(db, user_id)
    revoked_roles = await revoke_all_platform_roles(
        db,
        user_id,
        actor=Actor(ActorType.ADMIN, actor_id),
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
        actor_user_id=actor_id,
        ip_address=ip_address,
    )
    await publish(db, MFA_DISABLED, user_id=str(user_id))
    await db.commit()
    logger.info("admin.mfa_removed", user_id=str(user_id))
    return True


async def admin_revoke_session(
    db: AsyncSession,
    session_id: uuid.UUID,
    *,
    ip_address: str | None = None,
    actor_id: uuid.UUID | None = None,
) -> bool:
    """Revoke one refresh session (reason `admin`) under its owner's user lock.

    A session rotated meanwhile keeps its active successor; see
    `documentation/authentication.md#refresh-rotation`.

    Args:
        db: Session for this transaction; committed or rolled back here.
        session_id: The session to revoke.
        ip_address: Client IP of the admin's request, for the audit event.
        actor_id: The admin's user id; None for the shared sqladmin login.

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
        actor_user_id=actor_id,
        ip_address=ip_address,
    )
    await db.commit()
    logger.info("admin.session_revoked", user_id=str(user_id))
    return True


async def admin_revoke_user_session(
    db: AsyncSession,
    user_id: uuid.UUID,
    family_id: uuid.UUID,
    *,
    ip_address: str | None = None,
    actor_id: uuid.UUID,
) -> None:
    """End one live session (a login's family) of an account, for the admin API.

    Args:
        db: Session for this transaction; committed or rolled back here.
        user_id: The account.
        family_id: The session, as the id of `AdminSessionResponse`.
        ip_address: Client IP of the admin's request, for the audit event.
        actor_id: The admin.

    Raises:
        UserNotFoundError: No such user.
        SessionNotFoundError: The account has no live session with this id.
        OwnAccountError: The admin's own account.
        PlatformAccountProtectedError: The account is protected.
    """
    if await _lock_user_or_skip(db, user_id, actor_id) is None:
        raise UserNotFoundError
    revoked = await crud.revoke_family(
        db, user_id, family_id, reason="admin", skip_expired=True
    )
    if not revoked:
        await db.rollback()
        raise SessionNotFoundError
    await audit(
        db,
        AuditEventType.SESSION_REVOKED,
        user_id,
        details={"reason": "admin", "family_id": str(family_id)},
        actor=ActorType.ADMIN,
        actor_user_id=actor_id,
        ip_address=ip_address,
    )
    await db.commit()
    logger.info("admin.session_revoked", user_id=str(user_id))


async def admin_revoke_all_sessions(
    db: AsyncSession,
    user_id: uuid.UUID,
    *,
    ip_address: str | None = None,
    actor_id: uuid.UUID,
) -> None:
    """End every live session of an account, public and admin alike.

    Args:
        db: Session for this transaction; committed or rolled back here.
        user_id: The account.
        ip_address: Client IP of the admin's request, for the audit event.
        actor_id: The admin.

    Raises:
        UserNotFoundError: No such user.
        OwnAccountError: The admin's own account.
        PlatformAccountProtectedError: The account is protected.
    """
    if await _lock_user_or_skip(db, user_id, actor_id) is None:
        raise UserNotFoundError
    revoked = await crud.revoke_user_sessions(db, user_id, reason="admin")
    await audit(
        db,
        AuditEventType.SESSION_REVOKED,
        user_id,
        details={"reason": "admin", "revoked_sessions": revoked},
        actor=ActorType.ADMIN,
        actor_user_id=actor_id,
        ip_address=ip_address,
    )
    await db.commit()
    logger.info("admin.sessions_revoked", user_id=str(user_id), revoked=revoked)


async def admin_send_password_reset(
    db: AsyncSession,
    user_id: uuid.UUID,
    *,
    ip_address: str | None = None,
    actor_id: uuid.UUID,
) -> None:
    """Mail the account a password-reset link, as `POST /auth/password/forgot` would.

    The link goes to the account's stored address and is valid for an hour;
    it replaces the open reset links. Nothing else changes: the password and
    the sessions stay until the user resets.

    Args:
        db: Session for this transaction; committed or rolled back here.
        user_id: The account.
        ip_address: Client IP of the admin's request, for the audit event.
        actor_id: The admin.

    Raises:
        UserNotFoundError: No such user.
        AccountUnavailableError: The account is deactivated or admin-locked.
            A timed lock (failed sign-ins) does not refuse: the reset is the
            user's way out of it.
        OwnAccountError: The admin's own account.
        PlatformAccountProtectedError: The account is protected.
    """
    # The token row references the user: a missing one is refused before.
    if await crud.get_user_by_id(db, user_id) is None:
        await db.commit()
        raise UserNotFoundError
    # Lock order: email_tokens before users.
    token_id = await open_email_token(
        db, user_id, EmailTokenPurpose.RESET_PASSWORD, ADMIN_RESET_TOKEN_LIFETIME
    )
    user = await _lock_user_or_skip(db, user_id, actor_id)
    if user is None:  # pragma: no cover - read above, no account deletion exists
        raise UserNotFoundError
    # The same accounts the reset itself refuses (`reset_password`) and the
    # mail task skips; a timed lock is not one of them.
    if not user.is_active or user.is_admin_locked():
        await db.rollback()
        raise AccountUnavailableError
    await audit(
        db,
        AuditEventType.PASSWORD_RESET_SENT,
        user_id,
        details={"reason": "admin"},
        actor=ActorType.ADMIN,
        actor_user_id=actor_id,
        ip_address=ip_address,
    )
    await publish_token_email(db, token_id)
    await db.commit()
    logger.info("admin.password_reset_sent", user_id=str(user_id))
