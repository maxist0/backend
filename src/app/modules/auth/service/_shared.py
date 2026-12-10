"""Helpers shared by the auth flows: audit rows, header bounds, email tokens, topics."""

import secrets
import uuid
from datetime import timedelta
from typing import NoReturn

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import AppError, get_logger, hash_token, publish, utcnow
from app.modules.auth import crud
from app.modules.auth.errors import TokenExpiredError, TokenInvalidError, TokenUsedError
from app.modules.auth.models import (
    AuditEventType,
    AuthAuditLog,
    EmailToken,
    EmailTokenPurpose,
)

logger = get_logger(__name__)

# The outbox topics of the module; the mail tasks subscribe to them
# (`module` in the package `__init__`). Each message carries one row id.
EMAIL_TOKEN_ISSUED = "auth.email_token_issued"  # noqa: S105 - topic name, not a secret
ACCOUNT_LOCKED = "auth.account_locked"
EMAIL_CHANGE_REQUESTED = "auth.email_change_requested"
EMAIL_CHANGE_COMPLETED = "auth.email_change_completed"
TOPICS = (
    EMAIL_TOKEN_ISSUED,
    ACCOUNT_LOCKED,
    EMAIL_CHANGE_REQUESTED,
    EMAIL_CHANGE_COMPLETED,
)

# Header values are client-controlled; cut them to the column sizes in
# models.py (sessions, auth_audit_log) before storing them.
USER_AGENT_MAX_LENGTH = 512
DEVICE_HEADER_MAX_LENGTH = 255

# Counted from the request; a retried mail task keeps this expiry.
EMAIL_TOKEN_LIFETIME = timedelta(hours=24)
# Written when the mail is requested; the worker logs whether it was sent.
VERIFICATION_REQUESTED = "Verification email requested"


def bounded_header(request: Request | None, name: str, max_length: int) -> str | None:
    """Return a request header cut to `max_length` characters (or None)."""
    if request is None:
        return None
    value = request.headers.get(name)
    return value[:max_length] if value is not None else None


async def audit(
    db: AsyncSession,
    event: AuditEventType,
    user_id: uuid.UUID | None,
    request: Request | None = None,
    detail: str | None = None,
    *,
    ip_address: str | None = None,
) -> None:
    """Add an immutable audit-log entry to the caller's transaction.

    The client IP comes from `request`, or from `ip_address` for callers
    without one (the admin panel actions).
    """
    if request is not None and request.client is not None:
        ip_address = request.client.host
    log = AuthAuditLog(
        user_id=user_id,
        event_type=event,
        ip_address=ip_address,
        user_agent=bounded_header(request, "user-agent", USER_AGENT_MAX_LENGTH),
        detail=detail,
    )
    await crud.create_audit_log(db, log)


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
        The new token's id, for `publish_token_email` before the commit.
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


def refuse_email_token(
    state: crud.EmailTokenState | None, *purposes: EmailTokenPurpose
) -> NoReturn:
    """Raise the error that names why an email token was refused.

    See `documentation/authentication.md#pending-email-tokens`.

    Args:
        state: The token's state, read after the refusal; None if unknown.
        purposes: The purposes the endpoint accepts.

    Raises:
        TokenUsedError: The token was redeemed.
        TokenExpiredError: The token has expired.
        TokenInvalidError: Any other reason.
    """
    error: AppError
    if state is None or state.purpose not in purposes:
        reason = "unknown" if state is None else "other_purpose"
        error = TokenInvalidError()
    elif state.used:
        reason, error = "used", TokenUsedError()
    elif state.expired:
        reason, error = "expired", TokenExpiredError()
    else:
        reason, error = "closed", TokenInvalidError()
    logger.info(
        "auth.email_token_refused",
        user_id=str(state.user_id) if state is not None else None,
        reason=reason,
    )
    raise error
