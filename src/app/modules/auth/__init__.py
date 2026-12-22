"""Built-in auth module: the sign-in flows under `/auth`.

Register, login with its MFA step, refresh, logout, the password reset and
the email verification; the admin sign-in and step-up under `/admin/auth`
(ADR 0021). The account's data and the building blocks the flows use belong
to the users module, which this module depends on (ADR 0032); see
`documentation/authentication.md`. Its audit events go into the core audit
trail (`audit_events`).
"""

from app.core import (
    AdminContribution,
    AuditRef,
    Module,
    RuntimeSetting,
    Subscription,
)
from app.modules.auth import models, service, tasks
from app.modules.auth.router import admin_router, admin_sign_in_router, router

module = Module(
    name="auth",
    router=router,
    models=models,
    tasks=tasks,
    # Without it no one can sign in, the admin included.
    can_disable=False,
    audit_events=service.AuditEventType,
    audit_failures=(service.AuditEventType.ADMIN_LOGIN_FAILED,),
    # The sessions and their families are the users module's entities.
    audit_refs=(
        AuditRef(key="session_id", kind="users.session"),
        AuditRef(key="family_id", kind="users.session_family"),
    ),
    runtime_settings=(
        RuntimeSetting(
            name=service.ACCESS_TOKEN_EXPIRE_MINUTES,
            description="Minutes an access token of a user session is valid. A "
            "signed-out or blocked user keeps access until it runs out, so keep "
            "it short; the client refreshes it. Never longer than the session.",
            default=15,
            minimum=5,
            maximum=60,
        ),
        RuntimeSetting(
            name=service.REFRESH_TOKEN_EXPIRE_DAYS,
            description="Days a user stays signed in without using the app; each "
            "refresh starts them again. Capped by the maximum session lifetime.",
            default=30,
            minimum=1,
            maximum=90,
        ),
        RuntimeSetting(
            name=service.SESSION_MAX_LIFETIME_DAYS,
            description="Days after which a sign-in ends however active it is; "
            "the user signs in again. Applies to sign-ins from then on. Below "
            "the refresh-token lifetime it cuts that short.",
            default=90,
            minimum=1,
            maximum=365,
        ),
        RuntimeSetting(
            name=service.LOGIN_CHALLENGE_TTL_SECONDS,
            description="Seconds a sign-in waits for the MFA code after the "
            "password matched, before the user must enter the password again.",
            default=300,
            minimum=30,
            maximum=900,
        ),
        RuntimeSetting(
            name=service.LOGIN_CHALLENGE_MAX_ATTEMPTS,
            description="MFA codes one sign-in may try before the user must enter "
            "the password again. Wrong codes also count towards the account "
            "lock (users.login_max_attempts).",
            default=5,
            minimum=1,
            maximum=10,
        ),
    ),
    topics=service.TOPICS,
    subscriptions=(
        Subscription(service.EMAIL_TOKEN_ISSUED, tasks.send_token_email_task),
        Subscription(
            service.EMAIL_CHANGE_COMPLETED,
            tasks.send_email_change_completed_notice_task,
        ),
        Subscription(
            service.RECOVERY_CODE_USED, tasks.send_recovery_code_used_notice_task
        ),
    ),
    admin=AdminContribution(sign_in_router=admin_sign_in_router, router=admin_router),
)

__all__ = ["module"]
