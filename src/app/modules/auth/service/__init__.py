"""Business logic of the auth module.

Registration, login with lockout, refresh-token sessions, password reset and
change, email verification, the email change and the admin panel actions
(one audited transaction per user or session). Orchestrates crud, password
hashing, token creation, audit logging and the email tasks. Failures are
raised as the module's `AppError` subclasses (`app.modules.auth.errors`).

One file per flow; this package only re-exports their public names.
"""

from app.modules.auth.service.admin_actions import (
    admin_deactivate_user,
    admin_force_password_change,
    admin_lock_user,
    admin_reactivate_user,
    admin_revoke_session,
    admin_unlock_user,
)
from app.modules.auth.service.cleanup import (
    CLEANUP_BATCH_SIZE,
    CLEANUP_MAX_BATCHES,
    CleanupResult,
    cleanup_ended_auth_records,
)
from app.modules.auth.service.email_address import (
    request_email_change,
    resend_verification_email,
    verify_email,
)
from app.modules.auth.service.login import (
    LOCKOUTS,
    LOGIN_FAILURE_REASONS,
    LOGIN_FAILURES,
    authenticate_user,
)
from app.modules.auth.service.mail import (
    AccountLockedNotice,
    EmailChangeNotice,
    TokenEmail,
    prepare_account_locked_notice,
    prepare_email_change_notice,
    prepare_token_email,
    record_account_locked_notice,
)
from app.modules.auth.service.password import (
    change_password,
    forgot_password,
    reset_password,
)
from app.modules.auth.service.registration import register_user
from app.modules.auth.service.sessions import (
    REFRESH_TOKEN_REUSE,
    REFRESH_TOKEN_REUSE_TOLERATED,
    SessionFamily,
    SessionTokens,
    create_session_tokens,
    logout_all_sessions,
    logout_session,
    refresh_session,
)

__all__ = [
    "CLEANUP_BATCH_SIZE",
    "CLEANUP_MAX_BATCHES",
    "LOCKOUTS",
    "LOGIN_FAILURES",
    "LOGIN_FAILURE_REASONS",
    "REFRESH_TOKEN_REUSE",
    "REFRESH_TOKEN_REUSE_TOLERATED",
    "AccountLockedNotice",
    "CleanupResult",
    "EmailChangeNotice",
    "SessionFamily",
    "SessionTokens",
    "TokenEmail",
    "admin_deactivate_user",
    "admin_force_password_change",
    "admin_lock_user",
    "admin_reactivate_user",
    "admin_revoke_session",
    "admin_unlock_user",
    "authenticate_user",
    "change_password",
    "cleanup_ended_auth_records",
    "create_session_tokens",
    "forgot_password",
    "logout_all_sessions",
    "logout_session",
    "prepare_account_locked_notice",
    "prepare_email_change_notice",
    "prepare_token_email",
    "record_account_locked_notice",
    "refresh_session",
    "register_user",
    "request_email_change",
    "resend_verification_email",
    "reset_password",
    "verify_email",
]
