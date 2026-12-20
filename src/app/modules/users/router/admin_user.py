"""Admin route `GET /{user_id}`: one account in detail."""

import uuid

from fastapi import APIRouter, status

from app.core import DbSession, problem_responses
from app.modules.users import service
from app.modules.users.dependencies import AdminUser
from app.modules.users.router._shared import READ_DEPENDENCIES, READ_ERRORS
from app.modules.users.schemas import AdminUserResponse

router = APIRouter()


@router.get(
    "/{user_id}",
    status_code=status.HTTP_200_OK,
    summary="Get an account",
    dependencies=READ_DEPENDENCIES,
    responses=problem_responses(*READ_ERRORS),
)
async def get_user(
    user_id: uuid.UUID, db: DbSession, admin: AdminUser
) -> AdminUserResponse:
    """Return the account with its lock, MFA methods and platform roles.

    `manage_block` tells whether the calling admin may change it. Needs
    `users:user.read`; 404 `user_not_found`.
    """
    return await service.get_user_for_admin(db, admin.id, user_id)
