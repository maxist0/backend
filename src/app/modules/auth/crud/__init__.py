"""Data-access layer of the auth module.

Credentials, sessions, email tokens and the audit log, plus the lockout
counters and the per-user lock on `users`. PostgreSQL is the single source
of truth for sessions (refresh tokens); nothing is cached in Redis.

No function here commits or rolls back: the calling service owns the
transaction and decides when it ends.

One file per table; this package only re-exports their names.
"""

from app.modules.auth.crud.audit import audit_event_since, create_audit_log
from app.modules.auth.crud.email_tokens import (
    EmailTokenState,
    consume_email_token,
    create_email_token,
    delete_closed_email_tokens,
    get_email_token,
    get_email_token_state,
    invalidate_email_token,
    invalidate_open_email_tokens,
    invalidate_tokens_for_user_purpose,
    lock_open_email_token,
    set_email_token_hash,
    set_email_token_previous_email,
)
from app.modules.auth.crud.login_state import (
    clear_expired_lock,
    get_lock_state,
    lock_and_get_user,
    lock_user,
    record_successful_login,
    register_failed_login,
    reset_failed_logins,
)
from app.modules.auth.crud.passwords import (
    create_password_credential,
    get_password_version,
    mark_password_changed,
    mark_password_changed_if_unchanged,
    require_password_change,
    update_password_hash,
)
from app.modules.auth.crud.sessions import (
    SessionOwner,
    create_session,
    delete_ended_sessions,
    get_session_by_token_hash,
    get_session_owner,
    get_session_user_id,
    revoke_active_session,
    revoke_family,
    revoke_user_sessions,
    rotate_session,
    supersede_successor,
)

__all__ = [
    "EmailTokenState",
    "SessionOwner",
    "audit_event_since",
    "clear_expired_lock",
    "consume_email_token",
    "create_audit_log",
    "create_email_token",
    "create_password_credential",
    "create_session",
    "delete_closed_email_tokens",
    "delete_ended_sessions",
    "get_email_token",
    "get_email_token_state",
    "get_lock_state",
    "get_password_version",
    "get_session_by_token_hash",
    "get_session_owner",
    "get_session_user_id",
    "invalidate_email_token",
    "invalidate_open_email_tokens",
    "invalidate_tokens_for_user_purpose",
    "lock_and_get_user",
    "lock_open_email_token",
    "lock_user",
    "mark_password_changed",
    "mark_password_changed_if_unchanged",
    "record_successful_login",
    "register_failed_login",
    "require_password_change",
    "reset_failed_logins",
    "revoke_active_session",
    "revoke_family",
    "revoke_user_sessions",
    "rotate_session",
    "set_email_token_hash",
    "set_email_token_previous_email",
    "supersede_successor",
    "update_password_hash",
]
