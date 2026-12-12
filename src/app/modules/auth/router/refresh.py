"""Route `POST /auth/refresh`: a new access token for the refresh cookie."""

from fastapi import APIRouter, Request, Response, status

from app.core import (
    CrossSiteRequestError,
    DbSession,
    RateLimitedError,
    SameSiteOnly,
    SettingsDep,
    by_ip,
    get_logger,
    problem_responses,
    rate_limit,
)
from app.modules.auth import service
from app.modules.auth.errors import (
    InvalidRefreshTokenError,
)
from app.modules.auth.router._shared import (
    RefreshToken,
    delete_refresh_cookie_on,
    set_refresh_cookie,
    token_response,
)
from app.modules.auth.schemas import (
    TokenResponse,
)

logger = get_logger(__name__)
router = APIRouter()


@router.post(
    "/refresh",
    status_code=status.HTTP_200_OK,
    summary="Get a new access token",
    dependencies=[SameSiteOnly, rate_limit("auth.refresh.ip", "60/minute", key=by_ip)],
    responses=problem_responses(
        CrossSiteRequestError, InvalidRefreshTokenError, RateLimitedError
    ),
)
async def refresh_tokens(
    request: Request,
    response: Response,
    db: DbSession,
    settings: SettingsDep,
    raw_token: RefreshToken,
) -> TokenResponse:
    """Exchange the refresh cookie for a new access token.

    The refresh token is rotated: the cookie is replaced and the old token
    stops working. Presenting a rotated token again revokes all sessions of
    its family, except once within `REFRESH_TOKEN_REUSE_INTERVAL_SECONDS`
    (15 s by default) for the most recent one, when its answer was lost:
    that gets a new pair. No access token is needed. A refused cookie
    (unknown, expired, revoked or reused) is cleared with the 401.

    At most 60 refreshes per minute from one client address and 10 per
    minute for one login session; more get 429 with `Retry-After`, and the
    cookie stays valid.
    """
    try:
        tokens = await service.refresh_session(db, raw_token, request)
    except InvalidRefreshTokenError as exc:
        delete_refresh_cookie_on(exc, settings)
        raise
    set_refresh_cookie(response, tokens, settings)
    return token_response(tokens)
