"""Admin route `DELETE /{user_id}/mfa`: remove every second factor."""

import uuid

from fastapi import APIRouter, Request, Response, status

from app.core import DbSession, problem_responses
from app.modules.users import service
from app.modules.users.dependencies import AdminUser
from app.modules.users.router._shared import (
    ACTION_DEPENDENCIES,
    ACTION_ERRORS,
    client_ip,
)

router = APIRouter()


@router.delete(
    "/{user_id}/mfa",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    summary="Remove the second factors of an account",
    dependencies=ACTION_DEPENDENCIES,
    responses=problem_responses(*ACTION_ERRORS),
)
async def remove_user_mfa(
    user_id: uuid.UUID, request: Request, db: DbSession, admin: AdminUser
) -> None:
    """Remove every MFA method and recovery code of the account.

    For a user who lost the app and the codes: ends all sessions and
    revokes the account's platform roles; the user gets a notice. Without
    MFA nothing changes, also 204. Needs `users:user.manage` and a recent
    second factor; the guard rules apply. 404 `user_not_found`.
    """
    await service.run_admin_action(
        db,
        service.admin_remove_mfa,
        user_id,
        actor_id=admin.id,
        ip_address=client_ip(request),
    )
