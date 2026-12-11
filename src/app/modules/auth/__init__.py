"""Built-in auth module: credentials, sessions and email tokens.

It depends on the users module; see `documentation/authentication.md`. Its
audit events go into the core audit trail (`audit_events`).
"""

from app.core import AdminContribution, Module, Subscription
from app.modules.auth import models, service, tasks
from app.modules.auth.admin import VIEWS
from app.modules.auth.router import router

module = Module(
    name="auth",
    router=router,
    models=models,
    tasks=tasks,
    # Without it no one can sign in, the admin included.
    can_disable=False,
    audit_events=service.AuditEventType,
    topics=service.TOPICS,
    subscriptions=(
        Subscription(service.EMAIL_TOKEN_ISSUED, tasks.send_token_email_task),
        Subscription(service.ACCOUNT_LOCKED, tasks.send_account_locked_notice_task),
        Subscription(
            service.EMAIL_CHANGE_REQUESTED,
            tasks.send_email_change_requested_notice_task,
        ),
        Subscription(
            service.EMAIL_CHANGE_COMPLETED,
            tasks.send_email_change_completed_notice_task,
        ),
    ),
    admin=AdminContribution(views=VIEWS),
)

__all__ = ["module"]
