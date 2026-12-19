"""`POST /orgs/{org_id}/role-assignments/{assignment_id}/revoke`: end a role."""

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
    LastOwnerError,
    OrganizationNotFoundError,
    OwnerOnlyError,
    OwnRoleAssignmentError,
    RoleAssignmentNotFoundError,
    RoleExceedsOwnPermissionsError,
)
from app.modules.organizations.schemas import RevokeRequest, RoleAssignmentResponse
from app.modules.users import Idempotent, PasswordChangeRequiredError, by_user

router = APIRouter()


@router.post(
    "/{org_id}/role-assignments/{assignment_id}/revoke",
    status_code=status.HTTP_200_OK,
    summary="Revoke a role assignment",
    dependencies=[
        rate_limit("organizations.role_assign.user", "30/minute", key=by_user),
        require_org_permission("organizations:role.assign"),
        Idempotent,
    ],
    responses=problem_responses(
        Unauthorized,
        PasswordChangeRequiredError,
        PermissionDeniedError,
        OwnRoleAssignmentError,
        OwnerOnlyError,
        RoleExceedsOwnPermissionsError,
        OrganizationNotFoundError,
        RoleAssignmentNotFoundError,
        LastOwnerError,
        422,
        RateLimitedError,
    ),
)
async def revoke_role_assignment(
    org_id: uuid.UUID,
    assignment_id: uuid.UUID,
    body: Annotated[RevokeRequest, Body()],
    request: Request,
    db: DbSession,
    registry: RegistryDep,
    member: OrgMember,
) -> RoleAssignmentResponse:
    """End a member's or a group's role assignment now, or cancel a scheduled one.

    The same rules as assigning apply. 409 `last_owner` for the last owner
    assignment without an end date; 404 `role_assignment_not_found` if it is
    unknown, revoked or ended.
    """
    return await service.revoke_role(
        db,
        registry,
        org_id,
        member.access,
        member.user_id,
        assignment_id,
        reason=body.reason,
        ip_address=request.client.host if request.client else None,
    )
