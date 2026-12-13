"""`GET` and `POST /orgs`: the caller's organizations, and founding one."""

from typing import Annotated

from fastapi import APIRouter, Body, Request, status

from app.core import (
    DbSession,
    Page,
    Pagination,
    RateLimitedError,
    Unauthorized,
    problem_responses,
    rate_limit,
)
from app.modules.organizations import service
from app.modules.organizations.schemas import (
    CreateOrganizationRequest,
    MyOrganizationResponse,
    OrganizationResponse,
)
from app.modules.users import (
    CurrentUser,
    Idempotent,
    PasswordChangeRequiredError,
    by_user,
)

router = APIRouter()


@router.get(
    "",
    status_code=status.HTTP_200_OK,
    summary="List my organizations",
    responses=problem_responses(Unauthorized, PasswordChangeRequiredError, 422),
)
async def list_my_organizations(
    db: DbSession, current_user: CurrentUser, page: Pagination
) -> Page[MyOrganizationResponse]:
    """List the organizations the caller is an active member of, newest first."""
    return await service.list_my_organizations(db, current_user.id, page)


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    summary="Create an organization",
    dependencies=[
        rate_limit("organizations.create.user", "10/hour", key=by_user),
        Idempotent,
    ],
    responses=problem_responses(
        Unauthorized, PasswordChangeRequiredError, 422, RateLimitedError
    ),
)
async def create_organization(
    body: Annotated[CreateOrganizationRequest, Body()],
    request: Request,
    db: DbSession,
    current_user: CurrentUser,
) -> OrganizationResponse:
    """Create an organization; the caller becomes its first member and owner.

    At most 10 per hour per user; more get 429 with `Retry-After`.
    """
    return await service.create_organization(
        db,
        current_user.id,
        body.name,
        request.client.host if request.client else None,
    )
