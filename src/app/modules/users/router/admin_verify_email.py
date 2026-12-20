"""Admin route `POST /{user_id}/verify-email`."""

import uuid

from fastapi import APIRouter, Request, status

from app.core import DbSession, problem_responses
from app.modules.users import service
from app.modules.users.dependencies import AdminUser
from app.modules.users.router._shared import (
    ACTION_DEPENDENCIES,
    ACTION_ERRORS,
    client_ip,
)
from app.modules.users.schemas import AdminUserResponse

router = APIRouter()


@router.post(
    "/{user_id}/verify-email",
    status_code=status.HTTP_200_OK,
    summary="Mark an email address verified",
    dependencies=ACTION_DEPENDENCIES,
    responses=problem_responses(*ACTION_ERRORS),
)
async def verify_email(
    user_id: uuid.UUID, request: Request, db: DbSession, admin: AdminUser
) -> AdminUserResponse:
    """Mark the account's address verified and close its verification links.

    Needs `users:user.manage` and a recent second factor (403
    `step_up_required`). Answers with the account; a no-op too. 403
    `own_account` and `platform_account_protected` by the guard rules.
    """
    return await service.run_admin_action(
        db,
        service.admin_verify_email,
        user_id,
        actor_id=admin.id,
        ip_address=client_ip(request),
    )
