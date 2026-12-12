"""`GET /catalogue`: the platform permissions for the role matrix."""

from fastapi import APIRouter, status

from app.core import Forbidden, RegistryDep, Unauthorized, problem_responses
from app.modules.permissions import service
from app.modules.permissions.schemas import PermissionCatalogueResponse
from app.modules.users import PasswordChangeRequiredError, require_platform_permission

router = APIRouter()


@router.get(
    "/catalogue",
    status_code=status.HTTP_200_OK,
    summary="Get the platform permission catalogue",
    dependencies=[require_platform_permission("permissions:platform_role.read")],
    responses=problem_responses(Unauthorized, PasswordChangeRequiredError, Forbidden),
)
async def get_platform_catalogue(registry: RegistryDep) -> PermissionCatalogueResponse:
    """Return every platform permission, grouped by module and resource.

    Each entry names the roles that hold it. Modules switched off by their
    kill switch are left out. 403 `permission_denied` without
    `permissions:platform_role.read`; 403 `mfa_required` in a session
    signed in without a second factor.
    """
    return service.permission_catalogue(registry, "platform")
