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
    NotAMemberError,
    OrganizationNotFoundError,
    OwnerOnlyError,
    OwnRoleAssignmentError,
    RoleAssignmentOverlapError,
    RoleExceedsOwnPermissionsError,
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
    role_id: Annotated[uuid.UUID | None, Query()] = None,
    include_closed: Annotated[bool, Query()] = False,
) -> Page[RoleAssignmentResponse]:
    """List the organization's role assignments, newest first.

    Without `include_closed` only active and scheduled ones; with it the
    revoked and ended ones too, which is the history.
    """
    return await service.list_role_assignments(
        db,
        org_id,
        page,
        user_id=user_id,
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
        Unauthorized,
        PasswordChangeRequiredError,
        PermissionDeniedError,
        OwnRoleAssignmentError,
        OwnerOnlyError,
        RoleExceedsOwnPermissionsError,
        OrganizationNotFoundError,
        RoleNotFoundError,
        NotAMemberError,
        RoleAssignmentOverlapError,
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
    """Give a member a role from `starts_at` (default now) to `ends_at`.

    A member may hold several roles. Nobody assigns themselves (403
    `own_role_assignment`) or a role that holds permissions they do not
    have (403 `role_exceeds_own_permissions`); only owners assign `owner`
    (403 `owner_only`). 409 `not_a_member` for a non-member, 409
    `role_assignment_overlap` if the member holds the role in that range.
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
