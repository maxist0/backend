"""`GET` and `PATCH /orgs/{org_id}`: one organization."""

import uuid
from typing import Annotated

from fastapi import APIRouter, Body, Request, status

from app.core import (
    DbSession,
    PermissionDeniedError,
    RateLimitedError,
    Unauthorized,
    problem_responses,
    rate_limit,
)
from app.modules.organizations import service
from app.modules.organizations.dependencies import (
    MemberOnly,
    OrgMember,
    require_org_permission,
)
from app.modules.organizations.errors import OrganizationNotFoundError
from app.modules.organizations.schemas import (
    OrganizationResponse,
    UpdateOrganizationRequest,
)
from app.modules.users import Idempotent, PasswordChangeRequiredError, by_user

router = APIRouter()


@router.get(
    "/{org_id}",
    status_code=status.HTTP_200_OK,
    summary="Get an organization",
    dependencies=[MemberOnly],
    responses=problem_responses(
        Unauthorized, PasswordChangeRequiredError, OrganizationNotFoundError, 422
    ),
)
async def get_organization(org_id: uuid.UUID, db: DbSession) -> OrganizationResponse:
    """Return the organization; 404 `organization_not_found` for a non-member."""
    return await service.get_organization(db, org_id)


@router.patch(
    "/{org_id}",
    status_code=status.HTTP_200_OK,
    summary="Rename an organization",
    dependencies=[
        rate_limit("organizations.update.user", "30/minute", key=by_user),
        require_org_permission("organizations:organization.update"),
        Idempotent,
    ],
    responses=problem_responses(
        Unauthorized,
        PasswordChangeRequiredError,
        PermissionDeniedError,
        OrganizationNotFoundError,
        422,
        RateLimitedError,
    ),
)
async def rename_organization(
    org_id: uuid.UUID,
    body: Annotated[UpdateOrganizationRequest, Body()],
    request: Request,
    db: DbSession,
    member: OrgMember,
) -> OrganizationResponse:
    """Rename the organization; needs `organizations:organization.update`."""
    return await service.rename_organization(
        db,
        org_id,
        member.user_id,
        body.name,
        request.client.host if request.client else None,
    )
