"""`POST /orgs/{org_id}/roles/{role_id}/transfer`: hand a role over."""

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
from app.modules.organizations.dependencies import OrgMember, TransferAllowed
from app.modules.organizations.errors import (
    InvalidTransferError,
    LastOwnerError,
    NotAMemberError,
    NotRoleHolderError,
    OrganizationNotFoundError,
    OwnerOnlyError,
    OwnRoleAssignmentError,
    RoleAssignmentOverlapError,
    RoleExceedsOwnPermissionsError,
    RoleLimitReachedError,
    RoleNotFoundError,
)
from app.modules.organizations.schemas import RoleTransferResponse, TransferRoleRequest
from app.modules.users import Idempotent, PasswordChangeRequiredError, by_user

router = APIRouter()


@router.post(
    "/{org_id}/roles/{role_id}/transfer",
    status_code=status.HTTP_200_OK,
    summary="Transfer a role",
    dependencies=[
        rate_limit("organizations.role_assign.user", "30/minute", key=by_user),
        TransferAllowed,
        Idempotent,
    ],
    responses=problem_responses(
        InvalidTransferError,
        Unauthorized,
        PasswordChangeRequiredError,
        PermissionDeniedError,
        OwnRoleAssignmentError,
        OwnerOnlyError,
        RoleExceedsOwnPermissionsError,
        OrganizationNotFoundError,
        RoleNotFoundError,
        NotAMemberError,
        NotRoleHolderError,
        RoleAssignmentOverlapError,
        RoleLimitReachedError,
        LastOwnerError,
        422,
        RateLimitedError,
    ),
)
async def transfer_role(
    org_id: uuid.UUID,
    role_id: uuid.UUID,
    body: Annotated[TransferRoleRequest, Body()],
    request: Request,
    db: DbSession,
    registry: RegistryDep,
    member: OrgMember,
) -> RoleTransferResponse:
    """End the giver's assignment of the role and start the receiver's at that instant.

    At `at` (empty or past: now); the receiver keeps the role until the
    giver's assignment would have ended. The holder may hand over their own
    role; anyone else needs `organizations:role.assign` and the rules of
    assigning (403 `permission_denied`, `owner_only`,
    `role_exceeds_own_permissions`; 403 `own_role_assignment` as receiver).
    409 `not_role_holder` if the giver does not hold it directly then,
    `not_a_member`, `role_assignment_overlap`, `role_limit_reached`,
    `last_owner` for a scheduled transfer of the only owner.
    """
    return await service.transfer_role(
        db,
        registry,
        org_id,
        member.access,
        member.user_id,
        role_id,
        body,
        ip_address=request.client.host if request.client else None,
    )
