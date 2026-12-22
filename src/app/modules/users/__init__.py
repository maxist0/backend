"""Built-in users module: the account and everything the signed-in user manages.

The `User` entity, its credentials, sessions, email tokens and MFA methods,
the routes under `/users/me`, and the building blocks the sign-in flows of
the auth module use. Other modules use the names in `__all__`; it depends on
no other module (ADR 0032).
"""

from app.core import (
    AdminContribution,
    AdminNavItem,
    AuditRef,
    EntityKind,
    Module,
    Permission,
    RuntimeSetting,
    Subscription,
)
from app.modules.users import models, service, tasks
from app.modules.users.admin import VIEWS
from app.modules.users.dependencies import (
    AdminIdempotent,
    AdminToken,
    AdminUser,
    CurrentUser,
    Idempotent,
    OptionalUser,
    by_admin_user,
    by_user,
    require_platform_permission,
)
from app.modules.users.errors import PasswordChangeRequiredError, StepUpRequiredError
from app.modules.users.models import User
from app.modules.users.router import admin_router, router
from app.modules.users.router._shared import USER_MANAGE, USER_READ

# Every other module depends on the user entity, so it has no kill switch.
module = Module(
    name="users",
    router=router,
    models=models,
    tasks=tasks,
    can_disable=False,
    audit_events=service.AuditEventType,
    audit_failures=(service.AuditEventType.LOGIN_FAILED,),
    entities=(
        EntityKind(
            name="users.user",
            read_permission=USER_READ,
            resolve=service.user_labels,
            audit_columns=("actor", "target"),
        ),
        EntityKind(name="users.session", read_permission=USER_READ),
        # The rotations of one login share a family; the admin ends it whole.
        EntityKind(name="users.session_family", read_permission=USER_READ),
    ),
    audit_refs=(
        AuditRef(key="session_id", kind="users.session"),
        AuditRef(key="family_id", kind="users.session_family"),
    ),
    runtime_settings=(
        RuntimeSetting(
            name=service.LOGIN_MAX_ATTEMPTS,
            description="Wrong passwords or MFA codes in a row that lock an "
            "account for the lockout time. Lower is safer against guessing but "
            "lets anyone who knows a username lock its owner out more easily.",
            default=5,
            minimum=1,
            maximum=25,
        ),
        RuntimeSetting(
            name=service.LOGIN_LOCKOUT_SECONDS,
            description="Seconds an account stays locked after too many wrong "
            "passwords or MFA codes. A change applies to locks set from then on.",
            default=900,
            minimum=60,
            maximum=86_400,
        ),
        RuntimeSetting(
            name=service.CLEANUP_RETENTION_DAYS,
            description="Days ended sessions, closed email tokens and stale MFA "
            "setups are kept before the nightly cleanup deletes them. They hold "
            "IP addresses, user agents and email addresses, so keep it short; "
            "long enough to look into a recent incident.",
            default=30,
            minimum=1,
            maximum=365,
        ),
    ),
    topics=service.TOPICS,
    subscriptions=(
        Subscription(service.EMAIL_TOKEN_ISSUED, tasks.send_token_email_task),
        Subscription(service.ACCOUNT_LOCKED, tasks.send_account_locked_notice_task),
        Subscription(
            service.EMAIL_CHANGE_REQUESTED,
            tasks.send_email_change_requested_notice_task,
        ),
        Subscription(service.MFA_ENABLED, tasks.send_mfa_enabled_notice_task),
        Subscription(service.MFA_DISABLED, tasks.send_mfa_disabled_notice_task),
    ),
    permissions=(
        Permission(
            name=USER_READ,
            scope="platform",
            description="See accounts, their state and their sessions",
            default_roles=("admin", "support"),
        ),
        Permission(
            name=USER_MANAGE,
            scope="platform",
            description="Lock, deactivate and reset accounts and end their sessions",
            implies=(USER_READ,),
            sensitive=True,
            default_roles=("admin",),
        ),
    ),
    admin=AdminContribution(
        router=admin_router,
        nav=(
            AdminNavItem(
                label_key="admin.users.users",
                route="/admin/users",
                icon="users",
                permission=USER_READ,
            ),
        ),
        views=VIEWS,
    ),
)

__all__ = [
    "AdminIdempotent",
    "AdminToken",
    "AdminUser",
    "CurrentUser",
    "Idempotent",
    "OptionalUser",
    "PasswordChangeRequiredError",
    "StepUpRequiredError",
    "User",
    "by_admin_user",
    "by_user",
    "module",
    "require_platform_permission",
]
