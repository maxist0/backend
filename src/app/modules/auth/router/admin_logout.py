"""Admin route `POST /logout`: end the admin session.

Mounted under `<API_PREFIX>/admin/auth` without `admin_access` (ADR 0021).
"""

from fastapi import APIRouter, Request, Response, status

from app.core import (
    CrossSiteRequestError,
    DbSession,
    SameSiteOnly,
    SettingsDep,
    problem_responses,
)
from app.modules.auth import service
from app.modules.auth.errors import InvalidRefreshTokenError, SessionNotFoundError
from app.modules.auth.router._shared import (
    AdminRefreshToken,
    delete_refresh_cookie,
    delete_refresh_cookie_on,
)
from app.modules.users.models import SessionAudience

router = APIRouter()


@router.post(
    "/logout",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    summary="Sign out of the admin",
    dependencies=[SameSiteOnly],
    responses=problem_responses(
        CrossSiteRequestError, SessionNotFoundError, InvalidRefreshTokenError
    ),
)
async def admin_logout(
    request: Request,
    response: Response,
    db: DbSession,
    settings: SettingsDep,
    raw_token: AdminRefreshToken,
) -> None:
    """Revoke the admin session of the admin refresh cookie and clear the cookie.

    Like `POST /auth/logout`, for the admin session only; the public
    session of the same browser stays.
    """
    try:
        await service.logout_session(
            db, raw_token, request, audience=SessionAudience.ADMIN
        )
    except InvalidRefreshTokenError as exc:
        delete_refresh_cookie_on(exc, settings, admin=True)
        raise
    delete_refresh_cookie(response, settings, admin=True)
