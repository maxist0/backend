"""`GET /orgs/{org_id}/members/me/permissions`: what the caller may do there."""

import uuid

from fastapi import APIRouter, status

from app.core import DbSession, Unauthorized, problem_responses
from app.modules.organizations import service
from app.modules.organizations.dependencies import OrgMember
from app.modules.organizations.errors import OrganizationNotFoundError
from app.modules.organizations.schemas import MyPermissionsResponse
from app.modules.users import PasswordChangeRequiredError

router = APIRouter()


@router.get(
    "/{org_id}/members/me/permissions",
    status_code=status.HTTP_200_OK,
    summary="Get my permissions in an organization",
    responses=problem_responses(
        Unauthorized, PasswordChangeRequiredError, OrganizationNotFoundError, 422
    ),
)
async def get_my_permissions(
    org_id: uuid.UUID,  # noqa: ARG001 - in the path; OrgMember checks the membership
    member: OrgMember,
    db: DbSession,
) -> MyPermissionsResponse:
    """Return the caller's roles, groups and every permission they hold there.

    `roles` are held now, directly or through a group. The frontend shows
    only what these permissions allow; the API checks them on every request
    anyway.
    """
    return await service.my_permissions(
        db, member.org_id, member.user_id, member.access
    )
