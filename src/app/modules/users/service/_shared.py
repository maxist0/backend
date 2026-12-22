"""Helpers shared by the users flows: audit events, headers, email tokens, topics."""

import secrets
import uuid
from collections.abc import Mapping
from datetime import timedelta
from enum import StrEnum

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import (
    ActorType,
    AuditValue,
    hash_token,
    publish,
    record_audit,
    utcnow,
)
from app.modules.users import crud
from app.modules.users.models import EmailToken, EmailTokenPurpose

# Runtime settings of the module (`Module.runtime_settings`), read at the
# point of decision with `runtime_setting`.
LOGIN_MAX_ATTEMPTS = "users.login_max_attempts"
LOGIN_LOCKOUT_SECONDS = "users.login_lockout_seconds"
CLEANUP_RETENTION_DAYS = "users.cleanup_retention_days"


class AuditEventType(StrEnum):
    """The audit event types of the module, stored as `users.<value>`."""

    LOGIN_FAILED = "login_failed"
    ACCOUNT_LOCKED = "account_locked"
    ACCOUNT_UNLOCKED = "account_unlocked"
    ACCOUNT_LOCKED_NOTICE_SENT = "account_locked_notice_sent"
    ACCOUNT_DEACTIVATED = "account_deactivated"
    ACCOUNT_REACTIVATED = "account_reactivated"
    PASSWORD_CHANGED = "password_changed"  # noqa: S105 - audit event name, not a secret
    PASSWORD_CHANGE_FORCED = "password_change_forced"  # noqa: S105 - audit event name, not a secret
    EMAIL_CHANGE_REQUESTED = "email_change_requested"
    EMAIL_VERIFIED = "email_verified"
    SESSION_REVOKED = "session_revoked"
    MFA_ENABLED = "mfa_enabled"
    MFA_DISABLED = "mfa_disabled"
    RECOVERY_CODES_REGENERATED = "recovery_codes_regenerated"
    # An admin had a password-reset link mailed to the account.
    PASSWORD_RESET_SENT = "password_reset_sent"  # noqa: S105 - audit event name, not a secret


# The `name` of the module in the package `__init__`.
_MODULE = "users"

# The outbox topics of the module; its mail tasks subscribe to them
# (`module` in the package `__init__`). Each message carries one row id.
EMAIL_TOKEN_ISSUED = "users.email_token_issued"  # noqa: S105 - topic name, not a secret
ACCOUNT_LOCKED = "users.account_locked"
EMAIL_CHANGE_REQUESTED = "users.email_change_requested"
MFA_ENABLED = "users.mfa_enabled"
MFA_DISABLED = "users.mfa_disabled"
TOPICS = (
    EMAIL_TOKEN_ISSUED,
    ACCOUNT_LOCKED,
    EMAIL_CHANGE_REQUESTED,
    MFA_ENABLED,
    MFA_DISABLED,
)

# Header values are client-controlled; cut them to the column sizes of
# `sessions` (models.py) and `audit_event_pii` before storing them.
USER_AGENT_MAX_LENGTH = 512
DEVICE_HEADER_MAX_LENGTH = 255

# Counted from the request; a retried mail task keeps this expiry.
EMAIL_TOKEN_LIFETIME = timedelta(hours=24)


def bounded_header(request: Request | None, name: str, max_length: int) -> str | None:
    """Return a request header cut to `max_length` characters (or None)."""
    if request is None:
        return None
    value = request.headers.get(name)
    return value[:max_length] if value is not None else None


async def record_account_event(  # noqa: PLR0913 - the columns of one audit event
    db: AsyncSession,
    event_type: str,
    user_id: uuid.UUID,
    request: Request | None = None,
    details: Mapping[str, AuditValue] | None = None,
    *,
    actor: ActorType = ActorType.USER,
    actor_user_id: uuid.UUID | None = None,
    ip_address: str | None = None,
) -> None:
    """Add an audit event about the account `user_id` to the caller's transaction.

    The account is the event's target, and also its actor for
    `ActorType.USER`. The client IP comes from `request`, or from
    `ip_address` for callers without one (the admin panel actions). Each
    module wraps it with its own event types; see
    `documentation/audit.md#actors`.

    Args:
        db: The caller's session; not committed.
        event_type: `<module>.<value>` of a type the module declares.
        user_id: The account the event is about.
        request: For the client address and the user agent.
        details: JSON details without personal data.
        actor: Who caused the event.
        actor_user_id: The admin who acted, for `ActorType.ADMIN`; None for
            the shared sqladmin login.
        ip_address: The client address when there is no `request`.
    """
    if request is not None and request.client is not None:
        ip_address = request.client.host
    await record_audit(
        db,
        event_type,
        actor_type=actor,
        actor_user_id=user_id if actor is ActorType.USER else actor_user_id,
        target_user_id=user_id,
        details=details,
        ip_address=ip_address,
        user_agent=bounded_header(request, "user-agent", USER_AGENT_MAX_LENGTH),
    )


async def audit(  # noqa: PLR0913 - the columns of one audit event
    db: AsyncSession,
    event: AuditEventType,
    user_id: uuid.UUID,
    request: Request | None = None,
    details: Mapping[str, AuditValue] | None = None,
    *,
    actor: ActorType = ActorType.USER,
    actor_user_id: uuid.UUID | None = None,
    ip_address: str | None = None,
) -> None:
    """`record_account_event` with an event type of this module."""
    await record_account_event(
        db,
        f"{_MODULE}.{event.value}",
        user_id,
        request,
        details,
        actor=actor,
        actor_user_id=actor_user_id,
        ip_address=ip_address,
    )


async def open_email_token(
    db: AsyncSession,
    user_id: uuid.UUID,
    purpose: EmailTokenPurpose,
    valid_for: timedelta,
    new_email: str | None = None,
) -> uuid.UUID:
    """Replace the user's open tokens of `purpose` by a new one; no commit.

    The stored hash belongs to a value that is never sent; the worker
    re-keys the token. See `documentation/authentication.md#emails`.

    Returns:
        The new token's id, for the caller's outbox message before the commit.
    """
    token_id = uuid.uuid7()
    await crud.invalidate_tokens_for_user_purpose(db, user_id, purpose)
    await crud.create_email_token(
        db,
        EmailToken(
            id=token_id,
            user_id=user_id,
            purpose=purpose,
            token_hash=hash_token(secrets.token_urlsafe(32)),
            new_email=new_email,
            # The clock of `users.password_changed_at`, compared at redemption.
            created_at=utcnow(),
            expires_at=utcnow() + valid_for,
        ),
    )
    return token_id


async def publish_token_email(db: AsyncSession, token_id: uuid.UUID) -> None:
    """Have the mail of one email token sent once the caller commits.

    The message carries the token id only (ADR 0010); the worker reads the
    rest and re-keys the token.
    """
    await publish(db, EMAIL_TOKEN_ISSUED, token_id=str(token_id))
