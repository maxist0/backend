"""`GET /orgs/{org_id}/roles/{role_id}/changes`: the history of a custom role."""

import uuid

from fastapi import APIRouter, status

from app.core import (
    DbSession,
    Page,
    Pagination,
    PermissionDeniedError,
    Unauthorized,
    problem_responses,
)
from app.modules.organizations import service
from app.modules.organizations.dependencies import require_org_permission
from app.modules.organizations.errors import (
    OrganizationNotFoundError,
    RoleNotFoundError,
)
from app.modules.organizations.schemas import RoleChangeResponse
from app.modules.users import PasswordChangeRequiredError

router = APIRouter()


@router.get(
    "/{org_id}/roles/{role_id}/changes",
    status_code=status.HTTP_200_OK,
    summary="List the changes of a role",
    dependencies=[require_org_permission("organizations:role.read")],
    responses=problem_responses(
        Unauthorized,
        PasswordChangeRequiredError,
        PermissionDeniedError,
        OrganizationNotFoundError,
        RoleNotFoundError,
        422,
    ),
)
async def list_role_changes(
    org_id: uuid.UUID, role_id: uuid.UUID, db: DbSession, page: Pagination
) -> Page[RoleChangeResponse]:
    """List who changed a custom role, what and why, newest first.

    A deleted role keeps its history; default roles never change, so theirs
    is empty. 404 `role_not_found` if the organization never had the role.
    """
    return await service.list_role_changes(db, org_id, role_id, page)
