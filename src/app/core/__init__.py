"""Public facade of the core: modules import from here, never from the submodules.

The core never imports from `app.modules`. Importing this package reads no
settings and opens no connection.
"""

from app.core.admin import back_to_list, selected_ids, session_factory
from app.core.audit import (
    ActorType,
    AuditEvent,
    AuditEventPii,
    AuditSubject,
    AuditValue,
    forget_audit_subject,
    record_audit,
)
from app.core.cache import RedisDep, cached, invalidate
from app.core.config import Settings, SettingsDep, get_settings
from app.core.contract import (
    AdminContribution,
    AdminJob,
    AdminNavItem,
    Flag,
    Module,
    NotificationType,
    Permission,
    RuntimeSetting,
    Subscription,
    UserDataHooks,
)
from app.core.csrf import CrossSiteRequestError, SameSiteOnly
from app.core.database import (
    Base,
    CreatedAt,
    DbSession,
    Timestamps,
    UUIDPrimaryKey,
    utcnow,
    value_enum,
)
from app.core.errors import (
    AppError,
    BadRequest,
    Conflict,
    Forbidden,
    NotFound,
    ProblemDetail,
    RateLimitedError,
    Unauthorized,
    constraint_name,
    log_unexpected_error,
    problem_responses,
)
from app.core.idempotency import idempotent
from app.core.logging import get_logger
from app.core.mail import get_mailer, mail_delivery_error, send_templated_email
from app.core.outbox import already_processed, publish, record_delivery
from app.core.pagination import Page, Pagination, paginate
from app.core.rate_limiting import by_ip, by_ipv6_48, hit, rate_limit
from app.core.runtime import flag_enabled, runtime_setting
from app.core.security import (
    TokenData,
    create_access_token,
    decode_token,
    equalize_password_timing,
    hash_password,
    hash_token,
    login_admission_limiter,
    password_needs_rehash,
    verify_password,
    wait_like_password_verify,
)
from app.core.tasks import TaskDbSession, TransientTaskError, task

__all__ = [
    "ActorType",
    "AdminContribution",
    "AdminJob",
    "AdminNavItem",
    "AppError",
    "AuditEvent",
    "AuditEventPii",
    "AuditSubject",
    "AuditValue",
    "BadRequest",
    "Base",
    "Conflict",
    "CreatedAt",
    "CrossSiteRequestError",
    "DbSession",
    "Flag",
    "Forbidden",
    "Module",
    "NotFound",
    "NotificationType",
    "Page",
    "Pagination",
    "Permission",
    "ProblemDetail",
    "RateLimitedError",
    "RedisDep",
    "RuntimeSetting",
    "SameSiteOnly",
    "Settings",
    "SettingsDep",
    "Subscription",
    "TaskDbSession",
    "Timestamps",
    "TokenData",
    "TransientTaskError",
    "UUIDPrimaryKey",
    "Unauthorized",
    "UserDataHooks",
    "already_processed",
    "back_to_list",
    "by_ip",
    "by_ipv6_48",
    "cached",
    "constraint_name",
    "create_access_token",
    "decode_token",
    "equalize_password_timing",
    "flag_enabled",
    "forget_audit_subject",
    "get_logger",
    "get_mailer",
    "get_settings",
    "hash_password",
    "hash_token",
    "hit",
    "idempotent",
    "invalidate",
    "log_unexpected_error",
    "login_admission_limiter",
    "mail_delivery_error",
    "paginate",
    "password_needs_rehash",
    "problem_responses",
    "publish",
    "rate_limit",
    "record_audit",
    "record_delivery",
    "runtime_setting",
    "selected_ids",
    "send_templated_email",
    "session_factory",
    "task",
    "utcnow",
    "value_enum",
    "verify_password",
    "wait_like_password_verify",
]
