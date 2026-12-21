"""`GET /manifest`: what the admin panel shows the caller."""

from fastapi import APIRouter, status

from app.core import (
    DbSession,
    RegistryDep,
    Unauthorized,
    problem_responses,
)
from app.modules.admin import service
from app.modules.admin.schemas import AdminManifestResponse
from app.modules.users import AdminUser, PasswordChangeRequiredError

router = APIRouter()


@router.get(
    "/manifest",
    status_code=status.HTTP_200_OK,
    summary="Get the admin panel manifest",
    responses=problem_responses(Unauthorized, PasswordChangeRequiredError),
)
async def get_admin_manifest(
    db: DbSession,
    registry: RegistryDep,
    current_user: AdminUser,
) -> AdminManifestResponse:
    """Return the active modules, the sidebar entries and the external tools.

    Sidebar entries and tools are limited to what the caller's platform
    permissions allow; a module that is switched off contributes nothing.
    The answer is read fresh on every request.
    """
    return await service.admin_manifest(db, registry, current_user.id)
