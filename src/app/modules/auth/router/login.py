"""Routes `POST /auth/login` and `/auth/login/mfa`: the sign-in and its MFA step."""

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
    get_logger,
    problem_responses,
    rate_limit,
)
from app.modules.auth import service
from app.modules.auth.dependencies import authenticate_form_user
from app.modules.auth.errors import (
    InvalidMfaCodeError,
    LoginChallengeInvalidError,
)
from app.modules.auth.router._shared import (
    login_response,
    set_refresh_cookie,
)
from app.modules.auth.schemas import (
    LoginResponse,
    LoginResult,
    MfaChallengeResponse,
    MfaLoginRequest,
)
from app.modules.users import (
    User,
)
from app.modules.users.errors import (
    InvalidCredentialsError,
)

logger = get_logger(__name__)
router = APIRouter()


@router.post(
    "/login",
    status_code=status.HTTP_200_OK,
    response_model=LoginResult,
    summary="Sign in",
    dependencies=[
        SameSiteOnly,
        rate_limit("auth.login.ip", "20/minute", key=by_ip),
        rate_limit("auth.login.ipv6_48", "100/minute", key=by_ipv6_48),
    ],
    responses=problem_responses(
        CrossSiteRequestError, InvalidCredentialsError, 422, RateLimitedError
    ),
)
async def login(
    request: Request,
    response: Response,
    db: DbSession,
    settings: SettingsDep,
    result: Annotated[User | service.MfaChallenge, Depends(authenticate_form_user)],
) -> LoginResponse | MfaChallengeResponse:
    """Sign in with the OAuth2 password form (`username`, `password`).

    `username` takes the username or the account's email address, in any
    case. Returns an access token and the user. The refresh token is set as an
    httpOnly cookie for the auth routes. A wrong password, an unknown user and
    a locked or deactivated account all get the same 401. With
    `password_change_required` the session is restricted until the password
    is changed (`PUT /users/me/password`).

    An account with MFA gets `mfa_required: true`, a `challenge_token` and
    the usable `methods` instead, and no cookie; the sign-in finishes at
    `POST /auth/login/mfa` within `expires_in` seconds.

    At most 20 attempts per minute from one client address (an IPv6 client
    per /64, and 100 per minute per /48), and 10 per 15 minutes for one
    username or email address from one client address, whether the account
    exists or not; more get 429 with `Retry-After`.
    """
    if isinstance(result, service.MfaChallenge):
        return MfaChallengeResponse(
            challenge_token=result.token,
            expires_in=result.expires_in,
            methods=list(result.methods),
        )
    tokens = await service.create_session_tokens(db, result, request)
    set_refresh_cookie(response, tokens, settings)
    logger.info("auth.user_logged_in")
    return login_response(tokens, result)


@router.post(
    "/login/mfa",
    status_code=status.HTTP_200_OK,
    summary="Finish signing in with an MFA code",
    dependencies=[
        SameSiteOnly,
        rate_limit("auth.login_mfa.ip", "20/minute", key=by_ip),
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
async def login_mfa(
    body: MfaLoginRequest,
    request: Request,
    response: Response,
    db: DbSession,
    settings: SettingsDep,
) -> LoginResponse:
    """Finish a sign-in with the `challenge_token` of `POST /auth/login` and a code.

    `method` is `totp` for a code of the authenticator app or
    `recovery_code` for one of the recovery codes; each code works once.
    Returns what a sign-in without MFA returns, and sets the refresh
    cookie. A wrong code gets 401 `invalid_mfa_code` and counts
    like a wrong password towards the account lock. 401
    `login_challenge_invalid` means the sign-in must start again: the
    challenge expired, was used, had 5 codes already, or the account was
    locked, deactivated or its password changed. At most 20 attempts per
    minute from one client address; more get 429 with `Retry-After`.
    """
    result = await service.complete_mfa_login(
        db, body.challenge_token, body.method, body.code, request
    )
    set_refresh_cookie(response, result.tokens, settings)
    return login_response(result.tokens, result.user)
