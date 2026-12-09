"""The auth audit log."""

import uuid
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.auth.models import AuditEventType, AuthAuditLog


async def create_audit_log(db: AsyncSession, log: AuthAuditLog) -> AuthAuditLog:
    """Add an audit entry to the session."""
    db.add(log)
    return log


async def audit_event_since(
    db: AsyncSession, user_id: uuid.UUID, event: AuditEventType, since: datetime
) -> bool:
    """Tell whether the user has an audit row of `event` newer than `since`."""
    result = await db.execute(
        select(AuthAuditLog.id)
        .where(
            AuthAuditLog.user_id == user_id,
            AuthAuditLog.event_type == event,
            AuthAuditLog.created_at > since,
        )
        .limit(1)
    )
    return result.first() is not None
