"""`GET /orgs/{org_id}/members` and `DELETE .../members/{user_id}`."""

import uuid

from fastapi import APIRouter, Request, Response, status

from app.core import (
    DbSession,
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
    LastOwnerError,
    MemberExceedsOwnPermissionsError,
    MemberNotFoundError,
    OrganizationNotFoundError,
    OwnerOnlyError,
    OwnRoleAssignmentError,
)
from app.modules.organizations.schemas import MemberResponse
from app.modules.users import Idempotent, PasswordChangeRequiredError, by_user

router = APIRouter()


@router.get(
    "/{org_id}/members",
    status_code=status.HTTP_200_OK,
    summary="List the members of an organization",
    dependencies=[require_org_permission("organizations:member.read")],
    responses=problem_responses(
        Unauthorized,
        PasswordChangeRequiredError,
        PermissionDeniedError,
        OrganizationNotFoundError,
        422,
    ),
)
async def list_members(
    org_id: uuid.UUID, db: DbSession, page: Pagination
) -> Page[MemberResponse]:
    """List the active members with their roles and groups, newest first.

    `roles` are the roles each holds now, directly or through a group.
    """
    return await service.list_members(db, org_id, page)


@router.delete(
    "/{org_id}/members/{user_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    summary="Remove a member",
    dependencies=[
        rate_limit("organizations.member_remove.user", "30/minute", key=by_user),
        require_org_permission("organizations:member.remove"),
        Idempotent,
    ],
    responses=problem_responses(
        Unauthorized,
        PasswordChangeRequiredError,
        PermissionDeniedError,
        OwnRoleAssignmentError,
        OwnerOnlyError,
        MemberExceedsOwnPermissionsError,
        OrganizationNotFoundError,
        MemberNotFoundError,
        LastOwnerError,
        422,
        RateLimitedError,
    ),
)
async def remove_member(
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    request: Request,
    db: DbSession,
    registry: RegistryDep,
    member: OrgMember,
) -> None:
    """End a member's membership and revoke all their roles.

    The history stays. 403 `own_role_assignment` for oneself (use leave);
    403 `owner_only` when a non-owner removes an owner;
    403 `member_exceeds_own_permissions` when the member holds a permission
    the caller does not hold; 409 `last_owner`
    for the last owner without an end date; 404 `member_not_found`.
    """
    await service.remove_member(
        db,
        registry,
        org_id,
        member.access,
        member.user_id,
        user_id,
        request.client.host if request.client else None,
    )
