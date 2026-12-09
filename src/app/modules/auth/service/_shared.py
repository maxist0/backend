"""Helpers shared by the auth flows: audit rows, header bounds, email tokens."""

import secrets
import uuid
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import NoReturn

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession
from taskiq.exceptions import SendTaskError

from app.core import AppError, get_logger, hash_token, utcnow
from app.modules.auth import crud
from app.modules.auth.errors import TokenExpiredError, TokenInvalidError, TokenUsedError
from app.modules.auth.models import (
    AuditEventType,
    AuthAuditLog,
    EmailToken,
    EmailTokenPurpose,
)
from app.modules.auth.tasks import send_token_email_task

logger = get_logger(__name__)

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
        The new token's id, for `enqueue_token_email` after the commit.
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


async def enqueue_email(
    kiq: Callable[[str], Awaitable[object]],
    row_id: uuid.UUID,
    *,
    user_id: uuid.UUID,
    purpose: str,
) -> None:
    """Enqueue a mail task with one row id, after the commit.

    A broker failure is logged, not raised: the request's answer must not
    depend on the mail.

    Args:
        kiq: The task's `kiq` method.
        row_id: The email token's id, or the user's id for the lock notice;
            the only value enqueued (tasks get one row id, ADR 0010).
        user_id: The account the mail is about, for the log only.
        purpose: The mail's purpose, for the log only.
    """
    try:
        await kiq(str(row_id))
    except SendTaskError as exc:
        cause = exc.__cause__ or exc
        logger.error(
            "auth.email_enqueue_failed",
            user_id=str(user_id),
            purpose=purpose,
            error_type=type(cause).__name__,
        )


async def enqueue_token_email(
    token_id: uuid.UUID, user_id: uuid.UUID, purpose: EmailTokenPurpose
) -> None:
    """Enqueue the mail of one email token; see `enqueue_email`."""
    await enqueue_email(
        send_token_email_task.kiq, token_id, user_id=user_id, purpose=purpose.value
    )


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
