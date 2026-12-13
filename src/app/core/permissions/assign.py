"""Granting and revoking platform roles, each change an audit event.

The caller holds the user's `users` row lock and owns the transaction; the
lock serialises a grant against a second grant and against the removal of
the user's second factor. Rules the caller checks first (second factor,
verified account, no self-assignment): documentation/permissions.md#platform-roles.
"""

import uuid
from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import func, or_, select
from sqlalchemy.dialects.postgresql import Range
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit.models import CoreAuditEvent
from app.core.audit.write import Actor, record_audit
from app.core.contract import PlatformRole
from app.core.database import database_now
from app.core.permissions.errors import (
    InvalidValidityRangeError,
    PlatformRoleOverlapError,
)
from app.core.permissions.models import PlatformRoleAssignment

_Row = PlatformRoleAssignment


async def grant_platform_role(  # noqa: PLR0913 - every argument is a column of the row
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    role: PlatformRole,
    actor: Actor,
    starts_at: datetime | None = None,
    ends_at: datetime | None = None,
    reason: str | None = None,
    ip_address: str | None = None,
) -> PlatformRoleAssignment:
    """Give the user a platform role from `starts_at` (default now) to `ends_at`.

    A start in the past counts as now, so the history never claims a role
    was held before it was granted.

    Args:
        db: The caller's session; the caller holds the user's row lock and
            commits.
        user_id: The user who gets the role.
        role: The role.
        actor: Who grants it; `actor.user_id` is stored as `granted_by`.
        starts_at: Start of the time range; None or a past time means now.
        ends_at: End of the time range; None for open-ended.
        reason: Why, shown in the history.
        ip_address: Client IP of the request, for the audit event.

    Returns:
        The new assignment, flushed.

    Raises:
        InvalidValidityRangeError: `ends_at` is not after the start.
        PlatformRoleOverlapError: The user holds the role for part of the
            range already.
    """
    now = await database_now(db)
    start = max(starts_at, now) if starts_at is not None else now
    if ends_at is not None and ends_at <= start:
        raise InvalidValidityRangeError
    valid = Range(start, ends_at, bounds="[)")
    overlapping = await db.scalar(
        select(_Row.id)
        .where(
            _Row.user_id == user_id,
            _Row.role == role,
            _Row.revoked_at.is_(None),
            _Row.valid.overlaps(valid),
        )
        .limit(1)
    )
    if overlapping is not None:
        raise PlatformRoleOverlapError
    assignment = _Row(
        user_id=user_id,
        role=role,
        valid=valid,
        granted_by=actor.user_id,
        grant_reason=reason,
    )
    db.add(assignment)
    await db.flush()
    await _record(
        db,
        CoreAuditEvent.PLATFORM_ROLE_GRANTED,
        assignment,
        actor,
        ip_address,
        starts_at=start.isoformat(),
        ends_at=ends_at.isoformat() if ends_at is not None else None,
    )
    return assignment


async def revoke_platform_role(
    db: AsyncSession,
    assignment: PlatformRoleAssignment,
    *,
    actor: Actor,
    reason: str | None = None,
    ip_address: str | None = None,
) -> None:
    """End an assignment now; a scheduled one never starts.

    Args:
        db: The caller's session; the caller holds the user's row lock, has
            locked `assignment` (`lock_open_assignments`) and commits.
        assignment: An assignment that is neither revoked nor ended.
        actor: Who revokes it; `actor.user_id` is stored as `revoked_by`.
        reason: Why, shown in the history.
        ip_address: Client IP of the request, for the audit event.
    """
    now = await database_now(db)
    assignment.revoked_at = now
    assignment.revoked_by = actor.user_id
    assignment.revoke_reason = reason
    start = assignment.valid.lower
    # A scheduled range keeps its start for the history; an active one ends now.
    if start is not None and start < now:
        assignment.valid = Range(start, now, bounds="[)")
    await db.flush()
    await _record(
        db, CoreAuditEvent.PLATFORM_ROLE_REVOKED, assignment, actor, ip_address
    )


async def lock_open_assignments(
    db: AsyncSession,
    user_id: uuid.UUID,
    assignment_id: uuid.UUID | None = None,
) -> Sequence[PlatformRoleAssignment]:
    """Lock the user's assignments that are neither revoked nor ended.

    Args:
        db: The caller's session; the caller holds the user's row lock.
        user_id: The user.
        assignment_id: Only this assignment, if given.

    Returns:
        The locked assignments, oldest first.
    """
    query = (
        select(_Row)
        .where(
            _Row.user_id == user_id,
            _Row.revoked_at.is_(None),
            or_(func.upper_inf(_Row.valid), func.upper(_Row.valid) > func.now()),
        )
        .order_by(_Row.id)
        .with_for_update()
    )
    if assignment_id is not None:
        query = query.where(_Row.id == assignment_id)
    return (await db.scalars(query)).all()


async def revoke_all_platform_roles(
    db: AsyncSession,
    user_id: uuid.UUID,
    *,
    actor: Actor,
    reason: str,
    ip_address: str | None = None,
) -> int:
    """Revoke every active and scheduled platform role of the user.

    Args:
        db: The caller's session; the caller holds the user's row lock and
            commits.
        user_id: The user.
        actor: Who revokes them.
        reason: Why, stored on each assignment.
        ip_address: Client IP of the request, for the audit events.

    Returns:
        How many assignments were revoked.
    """
    assignments = await lock_open_assignments(db, user_id)
    for assignment in assignments:
        await revoke_platform_role(
            db, assignment, actor=actor, reason=reason, ip_address=ip_address
        )
    return len(assignments)


async def _record(
    db: AsyncSession,
    event: CoreAuditEvent,
    assignment: PlatformRoleAssignment,
    actor: Actor,
    ip_address: str | None,
    **extra: str | None,
) -> None:
    # The free-text reasons stay in the table: they may name people.
    await record_audit(
        db,
        event.event_type,
        actor_type=actor.actor_type,
        actor_user_id=actor.user_id,
        target_user_id=assignment.user_id,
        details={
            "assignment_id": str(assignment.id),
            "role": assignment.role.value,
            **extra,
        },
        ip_address=ip_address,
    )
