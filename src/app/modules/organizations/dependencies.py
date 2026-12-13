"""FastAPI dependencies of the organizations module: membership and permissions.

See documentation/organizations.md#checking.
"""

import uuid
from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, params

from app.core import (
    DbSession,
    PermissionDeniedError,
    RegistryDep,
    RequiredPermission,
    bind_org,
    count_denied,
)
from app.modules.organizations import crud, service
from app.modules.organizations.errors import OrganizationNotFoundError
from app.modules.users import CurrentUser


@dataclass(frozen=True, slots=True)
class OrgContext:
    """The signed-in member of the organization the path names.

    Attributes:
        org_id: The organization.
        user_id: The member.
        access: What the member holds in it right now.
    """

    org_id: uuid.UUID
    user_id: uuid.UUID
    access: service.Access


async def get_org_member(
    org_id: uuid.UUID, user: CurrentUser, db: DbSession, registry: RegistryDep
) -> OrgContext:
    """The caller as an active member of the organization `{org_id}`.

    Binds the session to the organization (row-level security) and resolves
    the caller's permissions once per request: FastAPI caches a dependency
    for the request, so every guard of a route shares this result.

    Raises:
        OrganizationNotFoundError: Unknown organization or no active
            membership; one answer, so its existence stays hidden.
    """
    if await crud.get_active_membership(db, org_id, user.id) is None:
        raise OrganizationNotFoundError
    await bind_org(db, org_id)
    access = await service.resolve_access(db, registry, org_id, user.id)
    return OrgContext(org_id=org_id, user_id=user.id, access=access)


# The signed-in, active member of the organization in the path; 404 otherwise.
OrgMember = Annotated[OrgContext, Depends(get_org_member)]
# The same check for a route's `dependencies`, when it needs no context.
MemberOnly = Depends(get_org_member)


def require_org_permission(permission: str) -> params.Depends:
    """Route dependency: the caller holds an organization permission there.

    Deny by default; list it before `Idempotent`, so a replay is checked
    too. `create_app()` refuses to start if `permission` is not a declared
    organization permission.

    Args:
        permission: An organization permission, for example
            `organizations:role.assign`.

    Returns:
        The dependency, for a route's `dependencies`.
    """

    async def check(member: OrgMember) -> None:
        if permission not in member.access.permissions:
            count_denied(permission)
            raise PermissionDeniedError

    # Read by `create_app()` through `check_route_permissions`.
    check.required_permission = RequiredPermission(permission, "organization")  # ty: ignore[missing-attribute]  # a marker attribute on the function object
    return Depends(check)
