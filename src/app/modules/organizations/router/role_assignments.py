"""`GET` and `POST /orgs/{org_id}/role-assignments`: list and assign roles."""

import uuid
from typing import Annotated

from fastapi import APIRouter, Body, Query, Request, status

from app.core import (
    DbSession,
    InvalidValidityRangeError,
    Page,
    Pagination,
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
    GroupNotFoundError,
    NotAMemberError,
    OrganizationNotFoundError,
    OwnerNotAssignableToGroupError,
    OwnerOnlyError,
    OwnRoleAssignmentError,
    RoleAssignmentOverlapError,
    RoleExceedsOwnPermissionsError,
    RoleHasHolderLimitError,
    RoleLimitReachedError,
    RoleNotFoundError,
)
from app.modules.organizations.schemas import (
    CreateRoleAssignmentRequest,
    RoleAssignmentResponse,
)
from app.modules.users import Idempotent, PasswordChangeRequiredError, by_user

router = APIRouter()


@router.get(
    "/{org_id}/role-assignments",
    status_code=status.HTTP_200_OK,
    summary="List role assignments",
    dependencies=[require_org_permission("organizations:role.read")],
    responses=problem_responses(
        Unauthorized,
        PasswordChangeRequiredError,
        PermissionDeniedError,
        OrganizationNotFoundError,
        422,
    ),
)
async def list_role_assignments(
    *,
    org_id: uuid.UUID,
    db: DbSession,
    page: Pagination,
    user_id: Annotated[uuid.UUID | None, Query()] = None,
    group_id: Annotated[uuid.UUID | None, Query()] = None,
    role_id: Annotated[uuid.UUID | None, Query()] = None,
    include_closed: Annotated[bool, Query()] = False,
) -> Page[RoleAssignmentResponse]:
    """List the organization's role assignments to members and groups, newest first.

    `user_id` lists a member's own assignments (not those of their groups),
    `group_id` a group's. Without `include_closed` only active and scheduled
    ones; with it the revoked and ended ones too, which is the history.
    """
    return await service.list_role_assignments(
        db,
        org_id,
        page,
        user_id=user_id,
        group_id=group_id,
        role_id=role_id,
        include_closed=include_closed,
    )


@router.post(
    "/{org_id}/role-assignments",
    status_code=status.HTTP_201_CREATED,
    summary="Assign a role",
    dependencies=[
        rate_limit("organizations.role_assign.user", "30/minute", key=by_user),
        require_org_permission("organizations:role.assign"),
        Idempotent,
    ],
    responses=problem_responses(
        InvalidValidityRangeError,
        OwnerNotAssignableToGroupError,
        Unauthorized,
        PasswordChangeRequiredError,
        PermissionDeniedError,
        OwnRoleAssignmentError,
        OwnerOnlyError,
        RoleExceedsOwnPermissionsError,
        OrganizationNotFoundError,
        RoleNotFoundError,
        GroupNotFoundError,
        NotAMemberError,
        RoleAssignmentOverlapError,
        RoleLimitReachedError,
        RoleHasHolderLimitError,
        422,
        RateLimitedError,
    ),
)
async def assign_role(
    org_id: uuid.UUID,
    body: Annotated[CreateRoleAssignmentRequest, Body()],
    request: Request,
    db: DbSession,
    registry: RegistryDep,
    member: OrgMember,
) -> RoleAssignmentResponse:
    """Give a member (`user_id`) or a group (`group_id`) a role for a time range.

    A member may hold several roles, directly and through groups. Nobody
    assigns themselves or a group they belong to (403 `own_role_assignment`)
    or a role that holds permissions they do not have (403
    `role_exceeds_own_permissions`); only owners assign `owner` (403
    `owner_only`), and never to a group (400 `owner_not_assignable_to_group`).
    409 `not_a_member` for a non-member, `role_assignment_overlap` if the
    member or group holds the role in that range, `role_limit_reached` when
    the role has as many holders as it allows, `role_has_holder_limit` for a
    limited role and a group.
    """
    return await service.assign_role(
        db,
        registry,
        org_id,
        member.access,
        member.user_id,
        body,
        request.client.host if request.client else None,
    )
