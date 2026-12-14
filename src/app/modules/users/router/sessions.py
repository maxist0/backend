"""Routes under `/users/me/sessions`: the signed-in user's sessions.

Ending one is not `Idempotent`: a DELETE is idempotent by nature, and a
repeat answers 404.
"""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response, status

from app.core import (
    DbSession,
    Page,
    Pagination,
    RateLimitedError,
    TokenData,
    Unauthorized,
    problem_responses,
    rate_limit,
)
from app.modules.users import service
from app.modules.users.dependencies import (
    CurrentUser,
    by_user,
    get_current_token_data,
)
from app.modules.users.errors import PasswordChangeRequiredError, SessionNotFoundError
from app.modules.users.schemas import SessionResponse

router = APIRouter()


@router.get(
    "/me/sessions",
    status_code=status.HTTP_200_OK,
    summary="List my sessions",
    responses=problem_responses(Unauthorized, PasswordChangeRequiredError, 422),
)
async def list_my_sessions(
    db: DbSession,
    token_data: Annotated[TokenData, Depends(get_current_token_data)],
    current_user: CurrentUser,
    page: Pagination,
) -> Page[SessionResponse]:
    """List the signed-in user's sessions, newest login first.

    One item per login that can still be refreshed, on any device.
    `current` marks the session of this request's access token. Signed-out,
    revoked and expired sessions are not listed.
    """
    return await service.list_my_sessions(
        db, current_user.id, uuid.UUID(token_data.session_id), page
    )


@router.delete(
    "/me/sessions/{session_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    summary="End one of my sessions",
    dependencies=[
        rate_limit("users.session_revoke.user", "30/15 minutes", key=by_user)
    ],
    responses=problem_responses(
        Unauthorized,
        PasswordChangeRequiredError,
        SessionNotFoundError,
        422,
        RateLimitedError,
    ),
)
async def revoke_my_session(
    session_id: uuid.UUID,
    request: Request,
    db: DbSession,
    current_user: CurrentUser,
) -> None:
    """End one of the signed-in user's sessions; no password needed.

    Its refresh token stops working at once; an access token it already
    holds stays valid until it expires (minutes). Ending the calling
    session is allowed, but `POST /auth/logout` does that and clears the
    refresh cookie too. 404 `session_not_found` if the user has no live
    session with this id (another user's, unknown or ended). At most 30
    requests per 15 minutes per user; more get 429 with `Retry-After`.
    """
    await service.revoke_my_session(db, current_user.id, session_id, request)
