"""Admin routes `GET` and `DELETE /{user_id}/sessions`: an account's sessions."""

import uuid

from fastapi import APIRouter, Request, Response, status

from app.core import DbSession, Page, Pagination, problem_responses
from app.modules.users import service
from app.modules.users.dependencies import AdminToken, AdminUser
from app.modules.users.router._shared import (
    ACTION_DEPENDENCIES,
    ACTION_ERRORS,
    READ_DEPENDENCIES,
    READ_ERRORS,
    client_ip,
)
from app.modules.users.schemas import AdminSessionResponse

router = APIRouter()


@router.get(
    "/{user_id}/sessions",
    status_code=status.HTTP_200_OK,
    summary="List the sessions of an account",
    dependencies=READ_DEPENDENCIES,
    responses=problem_responses(*READ_ERRORS),
)
async def list_user_sessions(
    user_id: uuid.UUID, db: DbSession, page: Pagination, token: AdminToken
) -> Page[AdminSessionResponse]:
    """List the account's live sessions, public and admin, newest login first.

    The items are those of `GET /users/me/sessions` plus `audience`; `id`
    is the session for `DELETE /admin/users/{user_id}/sessions/{session_id}`.
    Needs `users:user.read`; 404 `user_not_found`.
    """
    return await service.list_user_sessions_for_admin(
        db, user_id, uuid.UUID(token.session_id), page
    )


@router.delete(
    "/{user_id}/sessions",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    summary="End all sessions of an account",
    dependencies=ACTION_DEPENDENCIES,
    responses=problem_responses(*ACTION_ERRORS),
)
async def revoke_user_sessions(
    user_id: uuid.UUID, request: Request, db: DbSession, admin: AdminUser
) -> None:
    """End every live session of the account, public and admin.

    Access tokens already issued stay valid until they expire. Needs
    `users:user.manage` and a recent second factor; the guard rules apply.
    """
    await service.admin_revoke_all_sessions(
        db, user_id, ip_address=client_ip(request), actor_id=admin.id
    )
