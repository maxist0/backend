"""Helpers shared by the auth flows: audit events, topics, `amr`, email tokens."""

import uuid
from collections.abc import Mapping
from enum import StrEnum
from typing import NoReturn

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import ActorType, AppError, AuditValue, get_logger, publish
from app.modules.auth.errors import TokenExpiredError, TokenInvalidError, TokenUsedError
from app.modules.users import crud as users_crud
from app.modules.users.models import EmailTokenPurpose
from app.modules.users.service import record_account_event

logger = get_logger(__name__)


# Runtime settings of the module (`Module.runtime_settings`), read at the
# point of decision with `runtime_setting`.
LOGIN_CHALLENGE_MAX_ATTEMPTS = "auth.login_challenge_max_attempts"
LOGIN_CHALLENGE_TTL_SECONDS = "auth.login_challenge_ttl_seconds"
ACCESS_TOKEN_EXPIRE_MINUTES = "auth.access_token_expire_minutes"  # noqa: S105 - a setting name, not a secret
REFRESH_TOKEN_EXPIRE_DAYS = "auth.refresh_token_expire_days"  # noqa: S105 - a setting name, not a secret
SESSION_MAX_LIFETIME_DAYS = "auth.session_max_lifetime_days"


class AuditEventType(StrEnum):
    """The audit event types of the module, stored as `auth.<value>`."""

    REGISTER = "register"
    LOGIN_SUCCESS = "login_success"
    # The password of a login matched; it waits for the MFA code.
    LOGIN_PASSWORD_VERIFIED = "login_password_verified"  # noqa: S105 - audit event name, not a secret
    EMAIL_VERIFICATION_SENT = "email_verification_sent"
    EMAIL_VERIFIED = "email_verified"
    EMAIL_CHANGED = "email_changed"
    PASSWORD_RESET_REQUESTED = "password_reset_requested"  # noqa: S105 - audit event name, not a secret
    PASSWORD_RESET_COMPLETED = "password_reset_completed"  # noqa: S105 - audit event name, not a secret
    SESSION_REVOKED = "session_revoked"
    # The previous refresh token was presented again within
    # REFRESH_TOKEN_REUSE_INTERVAL_SECONDS and got a new pair.
    REFRESH_REUSE_TOLERATED = "refresh_reuse_tolerated"
    # The admin sign-in: an admin session was created, or a right password
    # was refused because the account holds no platform role or has no
    # second factor (the reason is in the details, never in the answer).
    ADMIN_LOGIN_SUCCESS = "admin_login_success"
    ADMIN_LOGIN_FAILED = "admin_login_failed"
    # A second factor renewed an admin session's `auth_time`.
    STEP_UP = "step_up"


# The `name` of the module in the package `__init__`.
_MODULE = "auth"

# The outbox topics of the module; its tasks subscribe to them and send the
# mails through the users module. Each message carries one row id.
EMAIL_TOKEN_ISSUED = "auth.email_token_issued"  # noqa: S105 - topic name, not a secret
EMAIL_CHANGE_COMPLETED = "auth.email_change_completed"
RECOVERY_CODE_USED = "auth.recovery_code_used"
TOPICS = (EMAIL_TOKEN_ISSUED, EMAIL_CHANGE_COMPLETED, RECOVERY_CODE_USED)

# The `amr` claim (RFC 8176) of a login: the password alone, with a TOTP
# code, or with a recovery code (an MFA proof without a registered name).
AMR_PASSWORD = ("pwd",)
AMR_TOTP = ("pwd", "otp", "mfa")
AMR_RECOVERY_CODE = ("pwd", "mfa")


async def audit(
    db: AsyncSession,
    event: AuditEventType,
    user_id: uuid.UUID,
    request: Request | None = None,
    details: Mapping[str, AuditValue] | None = None,
    *,
    actor: ActorType = ActorType.USER,
) -> None:
    """Add an `auth.<event>` audit event about `user_id`; see `record_account_event`."""
    await record_account_event(
        db, f"{_MODULE}.{event.value}", user_id, request, details, actor=actor
    )


async def publish_token_email(db: AsyncSession, token_id: uuid.UUID) -> None:
    """Have the mail of one email token sent once the caller commits.

    The message carries the token id only (ADR 0010); the worker reads the
    rest and re-keys the token.
    """
    await publish(db, EMAIL_TOKEN_ISSUED, token_id=str(token_id))


def refuse_email_token(
    state: users_crud.EmailTokenState | None, *purposes: EmailTokenPurpose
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
