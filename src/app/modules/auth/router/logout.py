"""Routes `POST /auth/logout` and `/auth/logout-all`: signing out."""

from fastapi import APIRouter, Request, Response, status

from app.core import (
    CrossSiteRequestError,
    DbSession,
    SameSiteOnly,
    SettingsDep,
    Unauthorized,
    get_logger,
    problem_responses,
)
from app.modules.auth import service
from app.modules.auth.errors import (
    InvalidRefreshTokenError,
    SessionNotFoundError,
)
from app.modules.auth.router._shared import (
    RefreshToken,
    delete_refresh_cookie,
    delete_refresh_cookie_on,
)
from app.modules.users.dependencies import CurrentUserAllowPasswordChange

logger = get_logger(__name__)
router = APIRouter()


@router.post(
    "/logout",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    summary="Sign out this session",
    dependencies=[SameSiteOnly],
    responses=problem_responses(
        CrossSiteRequestError, SessionNotFoundError, InvalidRefreshTokenError
    ),
)
async def logout(
    request: Request,
    response: Response,
    db: DbSession,
    settings: SettingsDep,
    raw_token: RefreshToken,
) -> None:
    """Revoke the session of the refresh cookie and clear the cookie.

    No access token is needed. A refresh token that was already rotated is
    treated like reuse on refresh: all sessions of its family are revoked,
    the answer is 401 and the cookie is cleared.
    """
    try:
        await service.logout_session(db, raw_token, request)
    except InvalidRefreshTokenError as exc:
        delete_refresh_cookie_on(exc, settings)
        raise
    delete_refresh_cookie(response, settings)


@router.post(
    "/logout-all",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    summary="Sign out on all devices",
    dependencies=[SameSiteOnly],
    responses=problem_responses(CrossSiteRequestError, Unauthorized),
)
async def logout_all(
    request: Request,
    response: Response,
    db: DbSession,
    settings: SettingsDep,
    current_user: CurrentUserAllowPasswordChange,
) -> None:
    """Revoke every session of the signed-in user and clear the refresh cookie.

    Access tokens already issued stay valid until they expire
    (`ACCESS_TOKEN_EXPIRE_MINUTES`). Allowed while a password change is
    pending.
    """
    await service.logout_all_sessions(db, current_user.id, request)
    delete_refresh_cookie(response, settings)
