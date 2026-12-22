"""Helpers shared by the config use cases: the permissions, who changes and why."""

import uuid

from app.core import Actor, ActorType, AuditReason
from app.modules.config.schemas import ChangeReason

# The platform permissions of the config admin API (`Module.permissions`).
READ = "config:runtime.read"
MANAGE = "config:runtime.manage"

# The module's public runtime settings, read by the frontend through
# `GET /config`.
FRONTEND_ANALYTICS_ENABLED = "config.frontend_analytics_enabled"
FRONTEND_LOG_LEVEL = "config.frontend_log_level"


def change_by(admin_id: uuid.UUID, reason: ChangeReason) -> tuple[Actor, AuditReason]:
    """The admin as the actor, and the request's reason for the audit event."""
    return Actor(ActorType.ADMIN, admin_id), AuditReason(reason.category, reason.text)
