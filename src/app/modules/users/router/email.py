"""Route `PUT /users/me/email`: the signed-in user's email change."""

from fastapi import APIRouter, Request, Response, status

from app.core import (
    DbSession,
    RateLimitedError,
    Unauthorized,
    problem_responses,
    rate_limit,
)
from app.modules.users import service
from app.modules.users.dependencies import CurrentUser, Idempotent, by_user
from app.modules.users.errors import (
    EmailTakenError,
    EmailUnchangedError,
    PasswordChangeRequiredError,
    WrongPasswordError,
)
from app.modules.users.schemas import ChangeEmailRequest

router = APIRouter()


@router.put(
    "/me/email",
    status_code=status.HTTP_202_ACCEPTED,
    response_class=Response,
    summary="Change the email address",
    dependencies=[
        rate_limit("users.email_change.user", "5/15 minutes", key=by_user),
        Idempotent,
    ],
    responses=problem_responses(
        WrongPasswordError,
        EmailUnchangedError,
        Unauthorized,
        PasswordChangeRequiredError,
        EmailTakenError,
        422,
        RateLimitedError,
    ),
)
async def change_my_email(
    body: ChangeEmailRequest,
    request: Request,
    db: DbSession,
    current_user: CurrentUser,
) -> Response:
    """Request a new email address; requires the current password.

    A confirmation link goes to the new address. The account keeps its
    current address until the link is used (`POST /auth/email/verify`); a
    new request replaces the previous link. At most 5 attempts per 15
    minutes per user, and 3 links per hour to one new address from all
    accounts together (counted before the address is checked); more get 429
    with `Retry-After`.
    """
    await service.request_email_change(
        db, current_user, body.current_password, body.new_email, request
    )
    # FastAPI would render `None` as a `null` body; a 202 here has none.
    return Response(status_code=status.HTTP_202_ACCEPTED)
