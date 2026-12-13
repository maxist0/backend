"""`POST /orgs/{org_id}/members/me/leave`: leave an organization."""

import uuid

from fastapi import APIRouter, Request, Response, status

from app.core import (
    DbSession,
    RateLimitedError,
    RegistryDep,
    Unauthorized,
    problem_responses,
    rate_limit,
)
from app.modules.organizations import service
from app.modules.organizations.dependencies import OrgMember
from app.modules.organizations.errors import LastOwnerError, OrganizationNotFoundError
from app.modules.users import Idempotent, PasswordChangeRequiredError, by_user

router = APIRouter()


@router.post(
    "/{org_id}/members/me/leave",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    summary="Leave an organization",
    dependencies=[
        rate_limit("organizations.leave.user", "30/minute", key=by_user),
        Idempotent,
    ],
    responses=problem_responses(
        Unauthorized,
        PasswordChangeRequiredError,
        OrganizationNotFoundError,
        LastOwnerError,
        422,
        RateLimitedError,
    ),
)
async def leave_organization(
    org_id: uuid.UUID,
    request: Request,
    db: DbSession,
    registry: RegistryDep,
    member: OrgMember,
) -> None:
    """End the caller's membership and revoke all their roles.

    409 `last_owner` while the caller is the last owner without an end date:
    give the owner role to someone else first.
    """
    await service.leave(
        db,
        registry,
        org_id,
        member.user_id,
        request.client.host if request.client else None,
    )
