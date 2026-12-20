"""Reads of the core table `platform_role_assignments` for the admin user views.

No function commits or rolls back, and none takes a lock.
"""

import uuid
from collections.abc import Collection
from typing import Any

from sqlalchemy import ColumnElement, and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import PlatformRoleAssignment

_Row = PlatformRoleAssignment


def held_now() -> ColumnElement[bool]:
    """An assignment that counts right now (database clock)."""
    return and_(_Row.revoked_at.is_(None), _Row.valid.contains(func.now()))


def _held_or_scheduled() -> ColumnElement[Any]:
    # Any: the range functions have no SQLAlchemy type.
    return and_(
        _Row.revoked_at.is_(None),
        or_(func.upper_inf(_Row.valid), func.upper(_Row.valid) > func.now()),
    )


async def current_platform_roles(
    db: AsyncSession, user_ids: Collection[uuid.UUID]
) -> dict[uuid.UUID, list[str]]:
    """The platform roles each user holds right now, sorted by name."""
    if not user_ids:
        return {}
    result = await db.execute(
        select(_Row.user_id, _Row.role)
        .where(_Row.user_id.in_(user_ids), held_now())
        .order_by(_Row.role)
    )
    roles: dict[uuid.UUID, list[str]] = {}
    for user_id, role in result.all():
        roles.setdefault(user_id, []).append(role.value)
    return roles


async def held_or_scheduled_platform_roles(
    db: AsyncSession, user_id: uuid.UUID
) -> frozenset[str]:
    """The platform roles the user holds now or from a scheduled start."""
    result = await db.scalars(
        select(_Row.role).where(_Row.user_id == user_id, _held_or_scheduled())
    )
    return frozenset(role.value for role in result)
