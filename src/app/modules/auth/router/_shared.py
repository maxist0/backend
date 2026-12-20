"""Helpers of the auth routes: the refresh cookies and the token answers.

The public session's cookie is sent only to `<API_PREFIX>/auth`, the admin
session's only to `<API_PREFIX>/admin/auth`, each under its own name.
"""

from typing import Annotated

from fastapi import Depends, Response, status

from app.core import Settings
from app.modules.auth import service
from app.modules.auth.dependencies import (
    admin_refresh_cookie_name,
    get_admin_refresh_token_from_cookie,
    get_refresh_token_from_cookie,
    refresh_cookie_name,
)
from app.modules.auth.errors import InvalidRefreshTokenError
from app.modules.auth.schemas import LoginResponse, TokenResponse
from app.modules.users import User
from app.modules.users.service import user_to_response

RefreshToken = Annotated[str, Depends(get_refresh_token_from_cookie)]
AdminRefreshToken = Annotated[str, Depends(get_admin_refresh_token_from_cookie)]


def _cookie(settings: Settings, *, admin: bool) -> tuple[str, str]:
    # Name and path; the browser sends each cookie only to its own routes.
    if admin:
        return admin_refresh_cookie_name(settings), f"{settings.API_PREFIX}/admin/auth"
    return refresh_cookie_name(settings), f"{settings.API_PREFIX}/auth"


def set_refresh_cookie(
    response: Response,
    tokens: service.SessionTokens,
    settings: Settings,
    *,
    admin: bool = False,
) -> None:
    # `delete_refresh_cookie` repeats every attribute: a browser ignores a
    # deletion of a `__Secure-` cookie without `Secure`. No `Domain`, so the
    # cookie stays on the host that set it.
    name, path = _cookie(settings, admin=admin)
    response.set_cookie(
        key=name,
        value=tokens.refresh_token,
        max_age=tokens.refresh_max_age,
        path=path,
        secure=not settings.plain_http_allowed,
        httponly=True,
        samesite="strict",
    )


def delete_refresh_cookie(
    response: Response, settings: Settings, *, admin: bool = False
) -> None:
    name, path = _cookie(settings, admin=admin)
    response.delete_cookie(
        key=name,
        path=path,
        secure=not settings.plain_http_allowed,
        httponly=True,
        samesite="strict",
    )


def delete_refresh_cookie_on(
    exc: InvalidRefreshTokenError, settings: Settings, *, admin: bool = False
) -> None:
    # The error response replaces the injected `response`, so the deletion
    # travels in the error's headers.
    cleared = Response()
    delete_refresh_cookie(cleared, settings, admin=admin)
    exc.headers["Set-Cookie"] = cleared.headers["set-cookie"]


def accepted() -> Response:
    # FastAPI would render `None` as a `null` body; a 202 here has none.
    return Response(status_code=status.HTTP_202_ACCEPTED)


def token_response(tokens: service.SessionTokens) -> TokenResponse:
    return TokenResponse(access_token=tokens.access_token, expires_in=tokens.expires_in)


def login_response(tokens: service.SessionTokens, user: User) -> LoginResponse:
    return LoginResponse(
        **token_response(tokens).model_dump(),
        user=user_to_response(user),
        password_change_required=user.password_change_required,
    )
