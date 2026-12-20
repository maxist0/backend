"""Admin routes `POST /{user_id}/deactivate` and `/reactivate`."""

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
    "/{user_id}/deactivate",
    status_code=status.HTTP_200_OK,
    summary="Deactivate an account",
    dependencies=ACTION_DEPENDENCIES,
    responses=problem_responses(*ACTION_ERRORS),
)
async def deactivate_user(
    user_id: uuid.UUID, request: Request, db: DbSession, admin: AdminUser
) -> AdminUserResponse:
    """Deactivate the account and end its sessions and email links.

    Needs `users:user.manage` and a recent second factor (403
    `step_up_required`). Answers with the account; a no-op too. 403
    `own_account` and `platform_account_protected` by the guard rules.
    """
    return await service.run_admin_action(
        db,
        service.admin_deactivate_user,
        user_id,
        actor_id=admin.id,
        ip_address=client_ip(request),
    )


@router.post(
    "/{user_id}/reactivate",
    status_code=status.HTTP_200_OK,
    summary="Reactivate an account",
    dependencies=ACTION_DEPENDENCIES,
    responses=problem_responses(*ACTION_ERRORS),
)
async def reactivate_user(
    user_id: uuid.UUID, request: Request, db: DbSession, admin: AdminUser
) -> AdminUserResponse:
    """Reactivate a deactivated account; a lock stays.

    Needs `users:user.manage` and a recent second factor (403
    `step_up_required`). Answers with the account; a no-op too. 403
    `own_account` and `platform_account_protected` by the guard rules.
    """
    return await service.run_admin_action(
        db,
        service.admin_reactivate_user,
        user_id,
        actor_id=admin.id,
        ip_address=client_ip(request),
    )
