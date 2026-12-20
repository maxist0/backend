"""Admin route `GET /me`: the signed-in admin's own account."""

from fastapi import APIRouter, status

from app.core import Unauthorized, problem_responses
from app.modules.users import service
from app.modules.users.dependencies import AdminUser
from app.modules.users.errors import PasswordChangeRequiredError
from app.modules.users.schemas import UserResponse

router = APIRouter()


@router.get(
    "/me",
    status_code=status.HTTP_200_OK,
    summary="Get the signed-in admin",
    responses=problem_responses(Unauthorized, PasswordChangeRequiredError),
)
async def get_admin_me(current_user: AdminUser) -> UserResponse:
    """Return the account of the admin session, as `GET /users/me` does.

    Needs an admin access token and no permission. 403
    `password_change_required` while a forced password change is pending;
    it is made in the public API.
    """
    return service.user_to_response(current_user)
