"""Admin route `POST /{user_id}/password-reset`: mail a reset link."""

import uuid

from fastapi import APIRouter, Request, Response, status

from app.core import DbSession, problem_responses
from app.modules.users import service
from app.modules.users.dependencies import AdminUser
from app.modules.users.errors import AccountUnavailableError
from app.modules.users.router._shared import (
    ACTION_DEPENDENCIES,
    ACTION_ERRORS,
    client_ip,
)

router = APIRouter()


@router.post(
    "/{user_id}/password-reset",
    status_code=status.HTTP_202_ACCEPTED,
    response_class=Response,
    summary="Mail a password-reset link",
    dependencies=ACTION_DEPENDENCIES,
    responses=problem_responses(*ACTION_ERRORS, AccountUnavailableError),
)
async def send_password_reset(
    user_id: uuid.UUID, request: Request, db: DbSession, admin: AdminUser
) -> Response:
    """Mail the account a password-reset link, valid for an hour.

    The mail goes to the account's address; the password and the sessions
    stay until the user resets. 409 `account_unavailable` for a deactivated
    or admin-locked account; a timed lock (failed sign-ins) does not refuse.
    Needs `users:user.manage` and a recent second factor; the guard rules
    apply.
    """
    await service.admin_send_password_reset(
        db, user_id, ip_address=client_ip(request), actor_id=admin.id
    )
    # FastAPI would render `None` as a `null` body; a 202 here has none.
    return Response(status_code=status.HTTP_202_ACCEPTED)
