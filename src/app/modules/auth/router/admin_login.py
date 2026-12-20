"""Admin routes `POST /login` and `/login/mfa`: the admin sign-in and its MFA step.

Mounted under `<API_PREFIX>/admin/auth` without `admin_access` (ADR 0021).
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response, status

from app.core import (
    CrossSiteRequestError,
    DbSession,
    RateLimitedError,
    SameSiteOnly,
    SettingsDep,
    by_ip,
    by_ipv6_48,
    problem_responses,
    rate_limit,
)
from app.modules.auth import service
from app.modules.auth.dependencies import authenticate_admin_form_user
from app.modules.auth.errors import InvalidMfaCodeError, LoginChallengeInvalidError
from app.modules.auth.router._shared import login_response, set_refresh_cookie
from app.modules.auth.schemas import (
    LoginResponse,
    MfaChallengeResponse,
    MfaLoginRequest,
)
from app.modules.users.errors import InvalidCredentialsError
from app.modules.users.models import SessionAudience

router = APIRouter()


@router.post(
    "/login",
    status_code=status.HTTP_200_OK,
    summary="Sign in to the admin",
    dependencies=[
        SameSiteOnly,
        rate_limit("auth.admin_login.ip", "20/minute", key=by_ip),
        rate_limit("auth.admin_login.ipv6_48", "100/minute", key=by_ipv6_48),
    ],
    responses=problem_responses(
        CrossSiteRequestError, InvalidCredentialsError, 422, RateLimitedError
    ),
)
async def admin_login(
    challenge: Annotated[service.MfaChallenge, Depends(authenticate_admin_form_user)],
) -> MfaChallengeResponse:
    """Check the password of an admin sign-in (OAuth2 password form).

    Always answers with an MFA challenge (`mfa_required: true`); the session
    comes from `POST /admin/auth/login/mfa`. Only an account that holds a
    platform role and has a second factor gets one: a wrong password, an
    unknown user, a locked or deactivated account, an account without a
    platform role and one without a second factor all get the same 401
    `invalid_credentials`. At most 20 attempts per minute from one client
    address (an IPv6 client per /64, and 100 per minute per /48), and 10 per
    15 minutes for one login name from one client address.
    """
    return MfaChallengeResponse(
        challenge_token=challenge.token,
        expires_in=challenge.expires_in,
        methods=list(challenge.methods),
    )


@router.post(
    "/login/mfa",
    status_code=status.HTTP_200_OK,
    summary="Finish the admin sign-in with an MFA code",
    dependencies=[
        SameSiteOnly,
        rate_limit("auth.admin_login_mfa.ip", "20/minute", key=by_ip),
    ],
    # 400 `bad_request`: a body that is not JSON (FastAPI's parse error).
    responses=problem_responses(
        400,
        CrossSiteRequestError,
        LoginChallengeInvalidError,
        InvalidMfaCodeError,
        422,
        RateLimitedError,
    ),
)
async def admin_login_mfa(
    body: MfaLoginRequest,
    request: Request,
    response: Response,
    db: DbSession,
    settings: SettingsDep,
) -> LoginResponse:
    """Finish the admin sign-in with the challenge of `POST /admin/auth/login`.

    Like `POST /auth/login/mfa`, with a challenge of the admin sign-in only.
    Returns an admin access token (for `/admin/*` only) and the user, and
    sets the admin refresh cookie for `/admin/auth`. The admin session ends
    `ADMIN_SESSION_MAX_HOURS` after this sign-in, whatever the refreshes.
    401 `login_challenge_invalid` also when the account no longer holds a
    platform role.
    """
    result = await service.complete_mfa_login(
        db,
        body.challenge_token,
        body.method,
        body.code,
        request,
        audience=SessionAudience.ADMIN,
    )
    set_refresh_cookie(response, result.tokens, settings, admin=True)
    return login_response(result.tokens, result.user)
