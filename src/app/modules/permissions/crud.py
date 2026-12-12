"""Queries of the permissions module on the core's assignment table."""

import uuid

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import Pagination, PlatformRole, PlatformRoleAssignment, paginate

_Row = PlatformRoleAssignment


async def get_assignment_user(
    db: AsyncSession, assignment_id: uuid.UUID
) -> uuid.UUID | None:
    """The user of an assignment, or None if it does not exist."""
    return await db.scalar(select(_Row.user_id).where(_Row.id == assignment_id))


async def list_assignments(
    db: AsyncSession,
    page: Pagination,
    *,
    user_id: uuid.UUID | None,
    role: PlatformRole | None,
    include_closed: bool,
) -> tuple[list[PlatformRoleAssignment], str | None]:
    """One page of assignments, newest first.

    Args:
        db: The request's session.
        page: The route's pagination.
        user_id: Only this user's assignments.
        role: Only this role.
        include_closed: Also revoked and ended ones (the history).

    Returns:
        The page's rows and the next cursor.
    """
    statement = select(_Row)
    if user_id is not None:
        statement = statement.where(_Row.user_id == user_id)
    if role is not None:
        statement = statement.where(_Row.role == role)
    if not include_closed:
        statement = statement.where(
            _Row.revoked_at.is_(None),
            or_(func.upper_inf(_Row.valid), func.upper(_Row.valid) > func.now()),
        )
    return await paginate(db, statement, key=_Row.id, page=page)
