"""`PATCH` and `DELETE /orgs/{org_id}/groups/{group_id}`: change or delete a group."""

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
    GroupExceedsOwnPermissionsError,
    GroupNameTakenError,
    GroupNotFoundError,
    OrganizationNotFoundError,
)
from app.modules.organizations.schemas import GroupResponse, UpdateGroupRequest
from app.modules.users import Idempotent, PasswordChangeRequiredError, by_user

router = APIRouter()


@router.patch(
    "/{org_id}/groups/{group_id}",
    status_code=status.HTTP_200_OK,
    summary="Change a group",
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
        GroupNotFoundError,
        GroupNameTakenError,
        422,
        RateLimitedError,
    ),
)
async def update_group(
    org_id: uuid.UUID,
    group_id: uuid.UUID,
    body: Annotated[UpdateGroupRequest, Body()],
    request: Request,
    db: DbSession,
    member: OrgMember,
) -> GroupResponse:
    """Rename the group or change its description; a field left out stays."""
    return await service.update_group(
        db,
        org_id,
        member.user_id,
        group_id,
        body,
        request.client.host if request.client else None,
    )


@router.delete(
    "/{org_id}/groups/{group_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    summary="Delete a group",
    dependencies=[
        rate_limit("organizations.group_manage.user", "30/minute", key=by_user),
        require_org_permission("organizations:group.manage"),
        Idempotent,
    ],
    responses=problem_responses(
        Unauthorized,
        PasswordChangeRequiredError,
        PermissionDeniedError,
        GroupExceedsOwnPermissionsError,
        OrganizationNotFoundError,
        GroupNotFoundError,
        422,
        RateLimitedError,
    ),
)
async def delete_group(
    org_id: uuid.UUID,
    group_id: uuid.UUID,
    request: Request,
    db: DbSession,
    registry: RegistryDep,
    member: OrgMember,
) -> None:
    """Delete the group: its members leave it and its roles are revoked.

    The history stays, with the reason `group_deleted`. A caller who is not
    an owner deletes only a group whose roles hold nothing they lack (403
    `group_exceeds_own_permissions`).
    """
    await service.delete_group(
        db,
        registry,
        org_id,
        member.access,
        member.user_id,
        group_id,
        request.client.host if request.client else None,
    )
