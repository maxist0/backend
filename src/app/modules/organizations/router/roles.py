"""`GET /orgs/{org_id}/roles`: the organization's roles."""

import uuid

from fastapi import APIRouter, status

from app.core import (
    DbSession,
    PermissionDeniedError,
    RegistryDep,
    Unauthorized,
    problem_responses,
)
from app.modules.organizations import service
from app.modules.organizations.dependencies import require_org_permission
from app.modules.organizations.errors import OrganizationNotFoundError
from app.modules.organizations.schemas import RoleResponse
from app.modules.users import PasswordChangeRequiredError

router = APIRouter()


@router.get(
    "/{org_id}/roles",
    status_code=status.HTTP_200_OK,
    summary="List the roles of an organization",
    dependencies=[require_org_permission("organizations:role.read")],
    responses=problem_responses(
        Unauthorized,
        PasswordChangeRequiredError,
        PermissionDeniedError,
        OrganizationNotFoundError,
        422,
    ),
)
async def list_roles(
    org_id: uuid.UUID, db: DbSession, registry: RegistryDep
) -> list[RoleResponse]:
    """List the organization's roles with every permission each holds.

    The four default roles (`owner`, `admin`, `member`, `guest`) are the
    same in every organization and cannot be edited.
    """
    return await service.list_roles(db, registry, org_id)
