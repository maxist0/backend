"""`GET` and `POST /orgs/{org_id}/roles`: list the roles, create a custom role."""

import uuid
from typing import Annotated

from fastapi import APIRouter, Body, Request, status

from app.core import (
    DbSession,
    PermissionDeniedError,
    RateLimitedError,
    RegistryDep,
    Unauthorized,
    problem_responses,
    rate_limit,
)
from app.modules.organizations import service
from app.modules.organizations.dependencies import OrgMember, require_org_permission
from app.modules.organizations.errors import (
    CustomRoleLimitReachedError,
    OrganizationNotFoundError,
    RoleExceedsOwnPermissionsError,
    RoleNameTakenError,
    UnknownPermissionError,
)
from app.modules.organizations.schemas import CreateRoleRequest, RoleResponse
from app.modules.users import Idempotent, PasswordChangeRequiredError, by_user

router = APIRouter()


@router.get(
    "/{org_id}/roles",
    status_code=status.HTTP_200_OK,
    summary="List the roles of an organization",
    dependencies=[require_org_permission("organizations:role.read")],
    responses=problem_responses(
        Unauthorized,
        PasswordChangeRequiredError,
        PermissionDeniedError,
        OrganizationNotFoundError,
        422,
    ),
)
async def list_roles(
    org_id: uuid.UUID, db: DbSession, registry: RegistryDep
) -> list[RoleResponse]:
    """List the organization's roles with every permission each holds.

    The four default roles (`owner`, `admin`, `member`, `guest`) come first;
    they are the same in every organization and cannot be edited. Custom
    roles follow, oldest first.
    """
    return await service.list_roles(db, registry, org_id)


@router.post(
    "/{org_id}/roles",
    status_code=status.HTTP_201_CREATED,
    summary="Create a custom role",
    dependencies=[
        rate_limit("organizations.role_manage.user", "30/minute", key=by_user),
        require_org_permission("organizations:role.manage"),
        Idempotent,
    ],
    responses=problem_responses(
        UnknownPermissionError,
        Unauthorized,
        PasswordChangeRequiredError,
        PermissionDeniedError,
        RoleExceedsOwnPermissionsError,
        OrganizationNotFoundError,
        CustomRoleLimitReachedError,
        RoleNameTakenError,
        422,
        RateLimitedError,
    ),
)
async def create_role(
    org_id: uuid.UUID,
    body: Annotated[CreateRoleRequest, Body()],
    request: Request,
    db: DbSession,
    registry: RegistryDep,
    member: OrgMember,
) -> RoleResponse:
    """Create a role with a name, the ticked permissions and an optional holder limit.

    Implied permissions follow from the ticked ones. A caller who is not an
    owner creates only roles whose permissions they hold themselves (403
    `role_exceeds_own_permissions`). 400 `unknown_permission` for a name
    that is no organization permission; 409 `role_name_taken` (default role
    names count) and `custom_role_limit_reached`.
    """
    return await service.create_role(
        db,
        registry,
        org_id,
        member.access,
        member.user_id,
        body,
        request.client.host if request.client else None,
    )
