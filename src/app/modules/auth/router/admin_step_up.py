"""Admin route `POST /step-up`: renew the admin session's proof of a second factor.

Mounted under `<API_PREFIX>/admin/auth` behind `admin_access` (ADR 0021).
"""

import uuid

from fastapi import APIRouter, Request, status

from app.core import (
    DbSession,
    RateLimitedError,
    Unauthorized,
    problem_responses,
    rate_limit,
)
from app.modules.auth import service
from app.modules.auth.schemas import StepUpRequest, TokenResponse
from app.modules.users import (
    AdminToken,
    AdminUser,
    PasswordChangeRequiredError,
    by_admin_user,
)
from app.modules.users.errors import WrongMfaCodeError

router = APIRouter()


@router.post(
    "/step-up",
    status_code=status.HTTP_200_OK,
    summary="Confirm the admin session with a second factor",
    dependencies=[rate_limit("auth.step_up.user", "10/15 minutes", key=by_admin_user)],
    # 400 `bad_request`: a body that is not JSON (FastAPI's parse error).
    responses=problem_responses(
        400,
        WrongMfaCodeError,
        Unauthorized,
        PasswordChangeRequiredError,
        422,
        RateLimitedError,
    ),
)
async def admin_step_up(
    body: StepUpRequest,
    request: Request,
    db: DbSession,
    current_user: AdminUser,
    token: AdminToken,
) -> TokenResponse:
    """Show a second factor again, for the actions that need a recent one.

    `method` and `code` as in `POST /admin/auth/login/mfa`. Returns a new
    admin access token of the same session whose `auth_time` is now; the
    refresh cookie stays, and later refreshes keep the new `auth_time`. A
    route answering 403 `step_up_required` accepts the new token for
    `STEP_UP_MAX_AGE_MINUTES`. A wrong or used code gets 400
    `wrong_mfa_code` and counts like a wrong password towards the account
    lock; while the account is locked every code gets that answer. 401 when
    the session has ended. At most 10 attempts per 15 minutes per admin.
    """
    access = await service.step_up(
        db,
        current_user.id,
        uuid.UUID(token.session_id),
        body.method,
        body.code,
        request,
    )
    return TokenResponse(access_token=access.token, expires_in=access.expires_in)
