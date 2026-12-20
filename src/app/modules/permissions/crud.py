"""Queries of the permissions module on the core's assignment table."""

import uuid
from collections.abc import Collection

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import Pagination, PlatformRole, PlatformRoleAssignment, paginate
from app.modules.users import User

_Row = PlatformRoleAssignment


async def get_assignment_user_and_role(
    db: AsyncSession, assignment_id: uuid.UUID
) -> tuple[uuid.UUID, PlatformRole] | None:
    """The user and role of an assignment, or None if it does not exist."""
    row = (
        await db.execute(
            select(_Row.user_id, _Row.role).where(_Row.id == assignment_id)
        )
    ).one_or_none()
    return (row.user_id, row.role) if row is not None else None


async def get_assignment(
    db: AsyncSession, assignment_id: uuid.UUID
) -> PlatformRoleAssignment | None:
    """The assignment with this id in any state, or None."""
    return await db.get(_Row, assignment_id)


async def get_assignment_roles(
    db: AsyncSession, assignment_ids: Collection[uuid.UUID]
) -> dict[uuid.UUID, PlatformRole]:
    """The role of each existing assignment among `assignment_ids`, by id."""
    if not assignment_ids:
        return {}
    rows = await db.execute(
        select(_Row.id, _Row.role).where(_Row.id.in_(assignment_ids))
    )
    return {row.id: row.role for row in rows}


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


async def get_users(
    db: AsyncSession, user_ids: Collection[uuid.UUID]
) -> dict[uuid.UUID, User]:
    """The users with these ids, by id; an id without an account is missing."""
    if not user_ids:
        return {}
    rows = await db.scalars(select(User).where(User.id.in_(user_ids)))
    return {row.id: row for row in rows}
