"""Resolving a user's platform roles and permissions, and the check.

Resolved from PostgreSQL on every check: a start or end of a time range
takes effect to the second without a job or an invalidation. See
documentation/permissions.md#checking.
"""

import uuid
from collections.abc import Collection

from prometheus_client import Counter
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.contract import PlatformRole
from app.core.permissions.errors import MfaRequiredError, PermissionDeniedError
from app.core.permissions.models import PlatformRoleAssignment
from app.core.registry import Registry

DENIED = Counter(
    "authz_denied_total",
    "Permission checks that refused the caller, by permission.",
    ["permission"],
)

# `amr` value (RFC 8176) of a session whose login proved a second factor.
AMR_MULTI_FACTOR = "mfa"

_Row = PlatformRoleAssignment


async def platform_roles(
    db: AsyncSession, user_id: uuid.UUID
) -> frozenset[PlatformRole]:
    """The platform roles the user holds right now."""
    roles = await db.scalars(
        select(_Row.role).where(
            _Row.user_id == user_id,
            _Row.revoked_at.is_(None),
            _Row.valid.contains(func.now()),
        )
    )
    return frozenset(roles)


async def platform_permissions(
    db: AsyncSession, user_id: uuid.UUID, registry: Registry
) -> frozenset[str]:
    """The platform permissions the user holds right now, implications included."""
    held: set[str] = set()
    for role in await platform_roles(db, user_id):
        held |= registry.platform_role_permissions[role]
    return frozenset(held)


async def holds_platform_role(db: AsyncSession, user_id: uuid.UUID) -> bool:
    """Whether the user holds a platform role now or from a scheduled start."""
    found = await db.scalar(
        select(_Row.id)
        .where(
            _Row.user_id == user_id,
            _Row.revoked_at.is_(None),
            or_(func.upper_inf(_Row.valid), func.upper(_Row.valid) > func.now()),
        )
        .limit(1)
    )
    return found is not None


async def check_platform_permission(
    db: AsyncSession,
    registry: Registry,
    *,
    user_id: uuid.UUID,
    amr: Collection[str],
    permission: str,
) -> None:
    """Pass if the user holds `permission` in a session with a second factor.

    Args:
        db: The request's session.
        registry: The app's registry; it knows what each role holds.
        user_id: The signed-in user.
        amr: The session's authentication methods (token claim `amr`).
        permission: A declared platform permission.

    Raises:
        PermissionDeniedError: The user does not hold the permission.
        MfaRequiredError: The user holds it, but the session's login proved
            no second factor. Checked second, so a user without the
            permission learns nothing from the answer.
    """
    if permission not in await platform_permissions(db, user_id, registry):
        DENIED.labels(permission=permission).inc()
        raise PermissionDeniedError
    if AMR_MULTI_FACTOR not in amr:
        DENIED.labels(permission=permission).inc()
        raise MfaRequiredError
