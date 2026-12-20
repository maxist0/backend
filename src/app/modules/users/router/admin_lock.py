"""Admin routes `POST /{user_id}/lock` and `/unlock`: the admin lock."""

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
    "/{user_id}/lock",
    status_code=status.HTTP_200_OK,
    summary="Lock an account",
    dependencies=ACTION_DEPENDENCIES,
    responses=problem_responses(*ACTION_ERRORS),
)
async def lock_user(
    user_id: uuid.UUID, request: Request, db: DbSession, admin: AdminUser
) -> AdminUserResponse:
    """Lock the account indefinitely and end its sessions and email links.

    Needs `users:user.manage` and a recent second factor (403
    `step_up_required`). Answers with the account; a no-op too. 403
    `own_account` and `platform_account_protected` by the guard rules.
    """
    return await service.run_admin_action(
        db,
        service.admin_lock_user,
        user_id,
        actor_id=admin.id,
        ip_address=client_ip(request),
    )


@router.post(
    "/{user_id}/unlock",
    status_code=status.HTTP_200_OK,
    summary="Unlock an account",
    dependencies=ACTION_DEPENDENCIES,
    responses=problem_responses(*ACTION_ERRORS),
)
async def unlock_user(
    user_id: uuid.UUID, request: Request, db: DbSession, admin: AdminUser
) -> AdminUserResponse:
    """Lift any lock of the account and reset its failed sign-ins.

    Needs `users:user.manage` and a recent second factor (403
    `step_up_required`). Answers with the account; a no-op too. 403
    `own_account` and `platform_account_protected` by the guard rules.
    """
    return await service.run_admin_action(
        db,
        service.admin_unlock_user,
        user_id,
        actor_id=admin.id,
        ip_address=client_ip(request),
    )
