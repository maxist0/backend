"""Admin route `DELETE /{user_id}/sessions/{session_id}`: end one session."""

import uuid

from fastapi import APIRouter, Request, Response, status

from app.core import DbSession, problem_responses
from app.modules.users import service
from app.modules.users.dependencies import AdminUser
from app.modules.users.errors import SessionNotFoundError
from app.modules.users.router._shared import (
    ACTION_DEPENDENCIES,
    ACTION_ERRORS,
    client_ip,
)

router = APIRouter()


@router.delete(
    "/{user_id}/sessions/{session_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    summary="End one session of an account",
    dependencies=ACTION_DEPENDENCIES,
    responses=problem_responses(*ACTION_ERRORS, SessionNotFoundError),
)
async def revoke_user_session(
    user_id: uuid.UUID,
    session_id: uuid.UUID,
    request: Request,
    db: DbSession,
    admin: AdminUser,
) -> None:
    """End one live session of the account (its id from the session list).

    404 `session_not_found` if the account has no live session with this
    id. Needs `users:user.manage` and a recent second factor; the guard
    rules apply.
    """
    await service.admin_revoke_user_session(
        db, user_id, session_id, ip_address=client_ip(request), actor_id=admin.id
    )
