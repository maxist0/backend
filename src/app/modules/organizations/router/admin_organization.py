"""Admin route `GET /{org_id}`: one organization."""

import uuid

from fastapi import APIRouter, status

from app.core import DbSession, problem_responses
from app.modules.organizations import service
from app.modules.organizations.errors import OrganizationNotFoundError
from app.modules.organizations.router._shared import (
    ADMIN_READ_DEPENDENCIES,
    ADMIN_READ_ERRORS,
)
from app.modules.organizations.schemas import OrganizationResponse

router = APIRouter()


@router.get(
    "/{org_id}",
    status_code=status.HTTP_200_OK,
    summary="Show an organization",
    dependencies=ADMIN_READ_DEPENDENCIES,
    responses=problem_responses(*ADMIN_READ_ERRORS, OrganizationNotFoundError),
)
async def get_organization(org_id: uuid.UUID, db: DbSession) -> OrganizationResponse:
    """Show one organization, whether or not the admin is a member.

    404 `organization_not_found` if no organization has this id. Needs
    `organizations:organization.read`.
    """
    return await service.get_organization_for_admin(db, org_id)
