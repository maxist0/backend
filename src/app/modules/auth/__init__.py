"""Built-in auth module: the sign-in flows under `/auth`.

Register, login with its MFA step, refresh, logout, the password reset and
the email verification; the admin sign-in and step-up under `/admin/auth`
(ADR 0021). The account's data and the building blocks the flows use belong
to the users module, which this module depends on (ADR 0032); see
`documentation/authentication.md`. Its audit events go into the core audit
trail (`audit_events`).
"""

from app.core import AdminContribution, AuditRef, Module, Subscription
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
