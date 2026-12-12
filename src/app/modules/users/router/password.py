"""Route `PUT /users/me/password`: the signed-in user's password change."""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response, status

from app.core import (
    DbSession,
    RateLimitedError,
    TokenData,
    Unauthorized,
    problem_responses,
    rate_limit,
)
from app.modules.users import service
from app.modules.users.dependencies import (
    CurrentUserAllowPasswordChange,
    IdempotentAllowPasswordChange,
    by_user_allow_password_change,
    get_current_token_data,
)
from app.modules.users.errors import PasswordUnchangedError, WrongPasswordError
from app.modules.users.schemas import ChangePasswordRequest

router = APIRouter()


@router.put(
    "/me/password",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    summary="Change the password",
    dependencies=[
        rate_limit(
            "users.password_change.user",
            "5/15 minutes",
            key=by_user_allow_password_change,
        ),
        IdempotentAllowPasswordChange,
    ],
    responses=problem_responses(
        WrongPasswordError, PasswordUnchangedError, Unauthorized, 422, RateLimitedError
    ),
)
async def change_my_password(
    body: ChangePasswordRequest,
    request: Request,
    db: DbSession,
    token_data: Annotated[TokenData, Depends(get_current_token_data)],
    current_user: CurrentUserAllowPasswordChange,
) -> None:
    """Change the signed-in user's password; requires the current password.

    Every other session of the user is signed out; the calling session stays.
    Ends a forced password change (`password_change_required`). The new
    password must differ from the current one (400 `password_unchanged`).
    At most 5 attempts per 15 minutes per user; more get 429 with
    `Retry-After`.
    """
    await service.change_password(
        db=db,
        user_id=current_user.id,
        current_password=body.current_password,
        new_password=body.new_password,
        keep_session_family=uuid.UUID(token_data.session_id),
        request=request,
    )
