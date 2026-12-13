"""`GET /orgs/{org_id}/permissions/catalogue`: permissions for the role matrix."""

import uuid

from fastapi import APIRouter, status

from app.core import PermissionDeniedError, RegistryDep, Unauthorized, problem_responses
from app.modules.organizations import service
from app.modules.organizations.dependencies import require_org_permission
from app.modules.organizations.errors import OrganizationNotFoundError
from app.modules.permissions.schemas import PermissionCatalogueResponse
from app.modules.users import PasswordChangeRequiredError

router = APIRouter()


@router.get(
    "/{org_id}/permissions/catalogue",
    status_code=status.HTTP_200_OK,
    summary="Get the organization permission catalogue",
    dependencies=[require_org_permission("organizations:role.read")],
    responses=problem_responses(
        Unauthorized,
        PasswordChangeRequiredError,
        PermissionDeniedError,
        OrganizationNotFoundError,
        422,
    ),
)
async def get_catalogue(
    org_id: uuid.UUID,  # noqa: ARG001 - in the path; require_org_permission checks the membership
    registry: RegistryDep,
) -> PermissionCatalogueResponse:
    """Return every organization permission, grouped by module and resource.

    Each entry names the default roles that hold it, and whether it has an
    own-objects variant. Modules switched off by their kill switch are left
    out.
    """
    return service.catalogue(registry)
