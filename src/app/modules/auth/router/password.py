"""Routes `POST /auth/password/forgot` and `/reset`: the password reset by email."""

from fastapi import APIRouter, Request, Response, status

from app.core import (
    DbSession,
    RateLimitedError,
    by_ip,
    by_ipv6_48,
    get_logger,
    problem_responses,
    rate_limit,
)
from app.modules.auth import service
from app.modules.auth.errors import (
    TokenExpiredError,
    TokenInvalidError,
    TokenUsedError,
)
from app.modules.auth.router._shared import (
    accepted,
)
from app.modules.auth.schemas import (
    PasswordForgotRequest,
    PasswordResetRequest,
)
from app.modules.users import (
    Idempotent,
)
from app.modules.users.errors import (
    PasswordUnchangedError,
)

logger = get_logger(__name__)
router = APIRouter()


@router.post(
    "/password/forgot",
    status_code=status.HTTP_202_ACCEPTED,
    response_class=Response,
    summary="Request a password-reset email",
    dependencies=[
        rate_limit("auth.password_forgot.ip", "5/15 minutes", key=by_ip),
        rate_limit("auth.password_forgot.ipv6_48", "25/15 minutes", key=by_ipv6_48),
        Idempotent,
    ],
    responses=problem_responses(422, RateLimitedError),
)
async def password_forgot(
    body: PasswordForgotRequest, request: Request, db: DbSession
) -> Response:
    """Send a password-reset link if the address belongs to an account.

    The answer is the same whether or not it does. At most 5 requests per
    15 minutes from one client address (an IPv6 client per /64, and 25 per
    /48) and 3 per hour for one email address, whether it belongs to an
    account or not; more get 429 with `Retry-After`.
    """
    await service.forgot_password(db, body.email, request)
    return accepted()


@router.post(
    "/password/reset",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    summary="Reset the password",
    dependencies=[
        rate_limit("auth.password_reset.ip", "10/15 minutes", key=by_ip),
        Idempotent,
    ],
    responses=problem_responses(
        TokenInvalidError,
        TokenExpiredError,
        TokenUsedError,
        PasswordUnchangedError,
        422,
        RateLimitedError,
    ),
)
async def password_reset(
    body: PasswordResetRequest, request: Request, db: DbSession
) -> None:
    """Set a new password with the token from the reset email.

    Every session of the account is signed out. A refused token gets 400
    with `token_used` (redeemed already), `token_expired`, or
    `token_invalid` for any other reason (unknown, replaced by a newer
    link, or closed). The current password is refused with 400
    `password_unchanged`; the link stays valid for another attempt. At
    most 10 attempts per 15 minutes from one client address; more get 429
    with `Retry-After`.
    """
    await service.reset_password(db, body.token, body.new_password, request)
