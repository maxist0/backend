"""`PATCH` and `DELETE /orgs/{org_id}/roles/{role_id}`: edit or delete a custom role."""

import uuid
from typing import Annotated

from fastapi import APIRouter, Body, Request, Response, status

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
    BuiltinRoleImmutableError,
    HoldersExceedLimitError,
    OrganizationNotFoundError,
    OwnRoleEditError,
    RoleAssignedToGroupError,
    RoleExceedsOwnPermissionsError,
    RoleInUseError,
    RoleNameTakenError,
    RoleNotFoundError,
    UnknownPermissionError,
)
from app.modules.organizations.schemas import RoleResponse, UpdateRoleRequest
from app.modules.users import Idempotent, PasswordChangeRequiredError, by_user

router = APIRouter()


@router.patch(
    "/{org_id}/roles/{role_id}",
    status_code=status.HTTP_200_OK,
    summary="Edit a custom role",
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
        BuiltinRoleImmutableError,
        OwnRoleEditError,
        RoleExceedsOwnPermissionsError,
        OrganizationNotFoundError,
        RoleNotFoundError,
        RoleNameTakenError,
        HoldersExceedLimitError,
        RoleAssignedToGroupError,
        422,
        RateLimitedError,
    ),
)
async def update_role(
    org_id: uuid.UUID,
    role_id: uuid.UUID,
    body: Annotated[UpdateRoleRequest, Body()],
    request: Request,
    db: DbSession,
    registry: RegistryDep,
    member: OrgMember,
) -> RoleResponse:
    """Change the name, description, holder limit or the list of ticked permissions.

    A field left out stays as it is; `permissions` replaces the whole list.
    Default roles answer 403 `builtin_role_immutable`. A caller who is not an
    owner edits no role they hold (403 `own_role_edit`) and no role that
    holds or would hold a permission they lack (403
    `role_exceeds_own_permissions`). 409 `holders_exceed_limit` for a limit
    below the active and scheduled holders, `role_assigned_to_group` for a
    limit on a role a group holds. Every change is kept in the role's history.
    """
    return await service.update_role(
        db,
        registry,
        org_id,
        member.access,
        member.user_id,
        role_id,
        body,
        ip_address=request.client.host if request.client else None,
    )


@router.delete(
    "/{org_id}/roles/{role_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    summary="Delete a custom role",
    dependencies=[
        rate_limit("organizations.role_manage.user", "30/minute", key=by_user),
        require_org_permission("organizations:role.manage"),
        Idempotent,
    ],
    responses=problem_responses(
        Unauthorized,
        PasswordChangeRequiredError,
        PermissionDeniedError,
        BuiltinRoleImmutableError,
        OwnRoleEditError,
        RoleExceedsOwnPermissionsError,
        OrganizationNotFoundError,
        RoleNotFoundError,
        RoleInUseError,
        422,
        RateLimitedError,
    ),
)
async def delete_role(
    org_id: uuid.UUID,
    role_id: uuid.UUID,
    request: Request,
    db: DbSession,
    registry: RegistryDep,
    member: OrgMember,
) -> None:
    """Delete a custom role; its history stays.

    409 `role_in_use` while someone holds it now or later, or an open
    invitation offers it. The same edit rules apply as for changing it.
    """
    await service.delete_role(
        db,
        registry,
        org_id,
        member.access,
        member.user_id,
        role_id,
        request.client.host if request.client else None,
    )
