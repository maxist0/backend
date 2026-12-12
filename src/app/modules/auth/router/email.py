"""Routes `POST /auth/email/verify` and `/verify/resend`: confirming an address."""

from fastapi import APIRouter, Request, Response, status

from app.core import (
    DbSession,
    RateLimitedError,
    Unauthorized,
    by_ip,
    get_logger,
    problem_responses,
    rate_limit,
)
from app.modules.auth import service
from app.modules.auth.errors import (
    EmailAlreadyVerifiedError,
    TokenExpiredError,
    TokenInvalidError,
    TokenUsedError,
)
from app.modules.auth.router._shared import (
    accepted,
)
from app.modules.auth.schemas import (
    EmailVerifyRequest,
)
from app.modules.users import (
    CurrentUser,
    Idempotent,
    PasswordChangeRequiredError,
    by_user,
)
from app.modules.users.errors import (
    EmailTakenError,
)

logger = get_logger(__name__)
router = APIRouter()


@router.post(
    "/email/verify",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    summary="Confirm an email address",
    dependencies=[
        rate_limit("auth.email_verify.ip", "10/15 minutes", key=by_ip),
        Idempotent,
    ],
    responses=problem_responses(
        TokenInvalidError,
        TokenExpiredError,
        TokenUsedError,
        EmailTakenError,
        422,
        RateLimitedError,
    ),
)
async def email_verify(
    body: EmailVerifyRequest, request: Request, db: DbSession
) -> None:
    """Redeem the token of a verification or email-change link.

    A verification link marks the address verified. An email-change link
    switches the account to the new address (409 `email_taken` if another
    account took it meanwhile). Each token works once. A refused token gets
    400 with `token_used`, `token_expired` or `token_invalid`, as on the
    password reset. At most 10 attempts per 15 minutes from one client
    address; more get 429 with `Retry-After`.
    """
    await service.verify_email(db, body.token, request)


@router.post(
    "/email/verify/resend",
    status_code=status.HTTP_202_ACCEPTED,
    response_class=Response,
    summary="Resend the verification email",
    dependencies=[
        rate_limit("auth.email_verify_resend.user", "3/hour", key=by_user),
        Idempotent,
    ],
    responses=problem_responses(
        EmailAlreadyVerifiedError,
        Unauthorized,
        PasswordChangeRequiredError,
        RateLimitedError,
    ),
)
async def email_verify_resend(
    request: Request, db: DbSession, current_user: CurrentUser
) -> Response:
    """Send a new verification link to the signed-in user's address.

    Earlier links stop working. At most 3 requests per hour per user and 3
    per hour to one address; more get 429 with `Retry-After`.
    """
    await service.resend_verification_email(db, current_user, request)
    return accepted()
