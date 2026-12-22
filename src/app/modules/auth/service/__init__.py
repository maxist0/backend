"""Business logic of the auth module: the sign-in flows, re-exported here.

Failures are raised as the module's `AppError` subclasses (`auth.errors`).
"""

from app.modules.auth.service._shared import (
    ACCESS_TOKEN_EXPIRE_MINUTES,
    AMR_PASSWORD,
    AMR_RECOVERY_CODE,
    AMR_TOTP,
    EMAIL_CHANGE_COMPLETED,
    EMAIL_TOKEN_ISSUED,
    LOGIN_CHALLENGE_MAX_ATTEMPTS,
    LOGIN_CHALLENGE_TTL_SECONDS,
    RECOVERY_CODE_USED,
    REFRESH_TOKEN_EXPIRE_DAYS,
    SESSION_MAX_LIFETIME_DAYS,
    TOPICS,
    AuditEventType,
    audit,
    publish_token_email,
    refuse_email_token,
)
from app.modules.auth.service.admin_session import (
    authenticate_admin,
    step_up,
)
from app.modules.auth.service.cleanup import (
    CLEANUP_BATCH_SIZE,
    CLEANUP_MAX_BATCHES,
    cleanup_ended_login_challenges,
)
from app.modules.auth.service.email_verification import (
    resend_verification_email,
    verify_email,
)
from app.modules.auth.service.login import (
    MfaChallenge,
    authenticate_user,
    open_challenge,
)
from app.modules.auth.service.mfa_login import (
    MfaLogin,
    complete_mfa_login,
)
from app.modules.auth.service.password_reset import (
    forgot_password,
    reset_password,
)
from app.modules.auth.service.registration import (
    register_user,
)
from app.modules.auth.service.sessions import (
    REFRESH_TOKEN_REUSE,
    REFRESH_TOKEN_REUSE_TOLERATED,
    AccessToken,
    SessionFamily,
    SessionTokens,
    audience_details,
    create_session_tokens,
    issue_access_token,
    logout_all_sessions,
    logout_session,
    refresh_session,
)

__all__ = [
    "ACCESS_TOKEN_EXPIRE_MINUTES",
    "AMR_PASSWORD",
    "AMR_RECOVERY_CODE",
    "AMR_TOTP",
    "CLEANUP_BATCH_SIZE",
    "CLEANUP_MAX_BATCHES",
    "EMAIL_CHANGE_COMPLETED",
    "EMAIL_TOKEN_ISSUED",
    "LOGIN_CHALLENGE_MAX_ATTEMPTS",
    "LOGIN_CHALLENGE_TTL_SECONDS",
    "RECOVERY_CODE_USED",
    "REFRESH_TOKEN_EXPIRE_DAYS",
    "REFRESH_TOKEN_REUSE",
    "REFRESH_TOKEN_REUSE_TOLERATED",
    "SESSION_MAX_LIFETIME_DAYS",
    "TOPICS",
    "AccessToken",
    "AuditEventType",
    "MfaChallenge",
    "MfaLogin",
    "SessionFamily",
    "SessionTokens",
    "audience_details",
    "audit",
    "authenticate_admin",
    "authenticate_user",
    "cleanup_ended_login_challenges",
    "complete_mfa_login",
    "create_session_tokens",
    "forgot_password",
    "issue_access_token",
    "logout_all_sessions",
    "logout_session",
    "open_challenge",
    "publish_token_email",
    "refresh_session",
    "refuse_email_token",
    "register_user",
    "resend_verification_email",
    "reset_password",
    "step_up",
    "verify_email",
]
