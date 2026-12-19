"""`GET` and `POST /orgs/{org_id}/groups`: list the groups, create one."""

import uuid
from typing import Annotated

from fastapi import APIRouter, Body, Request, status

from app.core import (
    DbSession,
    Page,
    Pagination,
    PermissionDeniedError,
    RateLimitedError,
    Unauthorized,
    problem_responses,
    rate_limit,
)
from app.modules.organizations import service
from app.modules.organizations.dependencies import OrgMember, require_org_permission
from app.modules.organizations.errors import (
    GroupLimitReachedError,
    GroupNameTakenError,
    OrganizationNotFoundError,
)
from app.modules.organizations.schemas import CreateGroupRequest, GroupResponse
from app.modules.users import Idempotent, PasswordChangeRequiredError, by_user

router = APIRouter()


@router.get(
    "/{org_id}/groups",
    status_code=status.HTTP_200_OK,
    summary="List the groups of an organization",
    dependencies=[require_org_permission("organizations:group.read")],
    responses=problem_responses(
        Unauthorized,
        PasswordChangeRequiredError,
        PermissionDeniedError,
        OrganizationNotFoundError,
        422,
    ),
)
async def list_groups(
    org_id: uuid.UUID, db: DbSession, page: Pagination
) -> Page[GroupResponse]:
    """List the organization's groups, newest first."""
    return await service.list_groups(db, org_id, page)


@router.post(
    "/{org_id}/groups",
    status_code=status.HTTP_201_CREATED,
    summary="Create a group",
    dependencies=[
        rate_limit("organizations.group_manage.user", "30/minute", key=by_user),
        require_org_permission("organizations:group.manage"),
        Idempotent,
    ],
    responses=problem_responses(
        Unauthorized,
        PasswordChangeRequiredError,
        PermissionDeniedError,
        OrganizationNotFoundError,
        GroupLimitReachedError,
        GroupNameTakenError,
        422,
        RateLimitedError,
    ),
)
async def create_group(
    org_id: uuid.UUID,
    body: Annotated[CreateGroupRequest, Body()],
    request: Request,
    db: DbSession,
    member: OrgMember,
) -> GroupResponse:
    """Create an empty group; roles are assigned to it like to a member.

    409 `group_name_taken` (regardless of case) and `group_limit_reached`.
    """
    return await service.create_group(
        db,
        org_id,
        member.user_id,
        body,
        request.client.host if request.client else None,
    )
