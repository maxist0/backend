"""`GET /me`: the caller's platform roles and permissions."""

from fastapi import APIRouter, status

from app.core import DbSession, RegistryDep, Unauthorized, problem_responses
from app.modules.permissions import service
from app.modules.permissions.schemas import MyPlatformAccessResponse
from app.modules.users import CurrentUser, PasswordChangeRequiredError

router = APIRouter()


@router.get(
    "/me",
    status_code=status.HTTP_200_OK,
    summary="Get my platform roles and permissions",
    responses=problem_responses(Unauthorized, PasswordChangeRequiredError),
)
async def get_my_platform_access(
    db: DbSession, registry: RegistryDep, current_user: CurrentUser
) -> MyPlatformAccessResponse:
    """Return the caller's active platform roles and every permission they hold.

    The admin frontend shows only what these permissions allow. A user
    without a platform role gets empty lists.
    """
    return await service.my_platform_access(db, registry, current_user.id)
