"""Admin route `POST /refresh`: a new admin access token for the admin cookie.

Mounted under `<API_PREFIX>/admin/auth` without `admin_access` (ADR 0021).
"""

from fastapi import APIRouter, Request, Response, status

from app.core import (
    CrossSiteRequestError,
    DbSession,
    RateLimitedError,
    SameSiteOnly,
    SettingsDep,
    by_ip,
    problem_responses,
    rate_limit,
)
from app.modules.auth import service
from app.modules.auth.errors import InvalidRefreshTokenError
from app.modules.auth.router._shared import (
    AdminRefreshToken,
    delete_refresh_cookie_on,
    set_refresh_cookie,
    token_response,
)
from app.modules.auth.schemas import TokenResponse
from app.modules.users.models import SessionAudience

router = APIRouter()


@router.post(
    "/refresh",
    status_code=status.HTTP_200_OK,
    summary="Get a new admin access token",
    dependencies=[
        SameSiteOnly,
        rate_limit("auth.admin_refresh.ip", "60/minute", key=by_ip),
    ],
    responses=problem_responses(
        CrossSiteRequestError, InvalidRefreshTokenError, RateLimitedError
    ),
)
async def admin_refresh_tokens(
    request: Request,
    response: Response,
    db: DbSession,
    settings: SettingsDep,
    raw_token: AdminRefreshToken,
) -> TokenResponse:
    """Exchange the admin refresh cookie for a new admin access token.

    Rotation, reuse detection and the limits of `POST /auth/refresh`, for
    the admin session only: a refresh token of the public sign-in is
    unknown here. The new token keeps the session's `auth_time`. Refused
    with 401 `invalid_refresh_token`, and the cookie cleared, also when the
    user no longer holds a platform role (the session is revoked).
    """
    try:
        tokens = await service.refresh_session(
            db, raw_token, request, audience=SessionAudience.ADMIN
        )
    except InvalidRefreshTokenError as exc:
        delete_refresh_cookie_on(exc, settings, admin=True)
        raise
    set_refresh_cookie(response, tokens, settings, admin=True)
    return token_response(tokens)
