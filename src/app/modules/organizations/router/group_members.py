"""`GET` and `POST /orgs/{org_id}/groups/{group_id}/members`: list and add members."""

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
    GroupExceedsOwnPermissionsError,
    GroupMemberOverlapError,
    GroupNotFoundError,
    NotAMemberError,
    OrganizationNotFoundError,
    OwnGroupMembershipError,
)
from app.modules.organizations.schemas import (
    AddGroupMemberRequest,
    GroupMemberResponse,
)
from app.modules.users import Idempotent, PasswordChangeRequiredError, by_user

router = APIRouter()


@router.get(
    "/{org_id}/groups/{group_id}/members",
    status_code=status.HTTP_200_OK,
    summary="List the members of a group",
    dependencies=[require_org_permission("organizations:group.read")],
    responses=problem_responses(
        Unauthorized,
        PasswordChangeRequiredError,
        PermissionDeniedError,
        OrganizationNotFoundError,
        GroupNotFoundError,
        422,
    ),
)
async def list_group_members(
    *,
    org_id: uuid.UUID,
    group_id: uuid.UUID,
    db: DbSession,
    page: Pagination,
    include_closed: Annotated[bool, Query()] = False,
) -> Page[GroupMemberResponse]:
    """List the group's member rows, newest first.

    Without `include_closed` only active and scheduled ones; with it the
    removed and ended ones too, which is the history.
    """
    return await service.list_group_members(
        db, org_id, group_id, page, include_closed=include_closed
    )


@router.post(
    "/{org_id}/groups/{group_id}/members",
    status_code=status.HTTP_201_CREATED,
    summary="Add a member to a group",
    dependencies=[
        rate_limit("organizations.group_manage.user", "30/minute", key=by_user),
        require_org_permission("organizations:group.manage"),
        Idempotent,
    ],
    responses=problem_responses(
        InvalidValidityRangeError,
        Unauthorized,
        PasswordChangeRequiredError,
        PermissionDeniedError,
        OwnGroupMembershipError,
        GroupExceedsOwnPermissionsError,
        OrganizationNotFoundError,
        GroupNotFoundError,
        NotAMemberError,
        GroupMemberOverlapError,
        422,
        RateLimitedError,
    ),
)
async def add_group_member(
    org_id: uuid.UUID,
    group_id: uuid.UUID,
    body: Annotated[AddGroupMemberRequest, Body()],
    request: Request,
    db: DbSession,
    registry: RegistryDep,
    member: OrgMember,
) -> GroupMemberResponse:
    """Put a member of the organization into the group from `starts_at` to `ends_at`.

    The member holds the group's roles while both last. Nobody adds
    themselves (403 `own_group_membership`); a caller who is not an owner
    adds only to a group whose roles hold nothing they lack (403
    `group_exceeds_own_permissions`). 409 `not_a_member`,
    `group_member_overlap`.
    """
    return await service.add_group_member(
        db,
        registry,
        org_id,
        member.access,
        member.user_id,
        group_id,
        body,
        ip_address=request.client.host if request.client else None,
    )
