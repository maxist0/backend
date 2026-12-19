"""`DELETE /orgs/{org_id}/groups/{group_id}/members/{user_id}`: take a member out."""

import uuid

from fastapi import APIRouter, Request, Response, status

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
    GroupExceedsOwnPermissionsError,
    GroupMemberNotFoundError,
    GroupNotFoundError,
    OrganizationNotFoundError,
    OwnGroupMembershipError,
)
from app.modules.users import Idempotent, PasswordChangeRequiredError, by_user

router = APIRouter()


@router.delete(
    "/{org_id}/groups/{group_id}/members/{user_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    summary="Remove a member from a group",
    dependencies=[
        rate_limit("organizations.group_manage.user", "30/minute", key=by_user),
        require_org_permission("organizations:group.manage"),
        Idempotent,
    ],
    responses=problem_responses(
        Unauthorized,
        PasswordChangeRequiredError,
        PermissionDeniedError,
        OwnGroupMembershipError,
        GroupExceedsOwnPermissionsError,
        OrganizationNotFoundError,
        GroupNotFoundError,
        GroupMemberNotFoundError,
        422,
        RateLimitedError,
    ),
)
async def remove_group_member(
    org_id: uuid.UUID,
    group_id: uuid.UUID,
    user_id: uuid.UUID,
    request: Request,
    db: DbSession,
    registry: RegistryDep,
    member: OrgMember,
) -> None:
    """End the member's place in the group now; a scheduled one never starts.

    The history stays. The same rules as adding apply; 404
    `group_member_not_found` if the user is neither an active nor a
    scheduled member of the group.
    """
    await service.remove_group_member(
        db,
        registry,
        org_id,
        member.access,
        member.user_id,
        group_id,
        user_id,
        ip_address=request.client.host if request.client else None,
    )
