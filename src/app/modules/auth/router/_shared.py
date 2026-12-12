"""Helpers of the auth routes: the refresh cookie and the token answers."""

from typing import Annotated

from fastapi import Depends, Response, status

from app.core import Settings
from app.modules.auth import service
from app.modules.auth.dependencies import (
    get_refresh_token_from_cookie,
    refresh_cookie_name,
)
from app.modules.auth.errors import InvalidRefreshTokenError
from app.modules.auth.schemas import LoginResponse, TokenResponse
from app.modules.users import User
from app.modules.users.service import user_to_response

RefreshToken = Annotated[str, Depends(get_refresh_token_from_cookie)]


def _cookie_path(settings: Settings) -> str:
    # The browser sends the refresh cookie only to the auth routes.
    return f"{settings.API_PREFIX}/auth"


def set_refresh_cookie(
    response: Response, tokens: service.SessionTokens, settings: Settings
) -> None:
    # `delete_refresh_cookie` repeats every attribute: a browser ignores a
    # deletion of a `__Secure-` cookie without `Secure`.
    response.set_cookie(
        key=refresh_cookie_name(settings),
        value=tokens.refresh_token,
        max_age=tokens.refresh_max_age,
        path=_cookie_path(settings),
        secure=not settings.plain_http_allowed,
        httponly=True,
        samesite="strict",
    )


def delete_refresh_cookie(response: Response, settings: Settings) -> None:
    response.delete_cookie(
        key=refresh_cookie_name(settings),
        path=_cookie_path(settings),
        secure=not settings.plain_http_allowed,
        httponly=True,
        samesite="strict",
    )


def delete_refresh_cookie_on(exc: InvalidRefreshTokenError, settings: Settings) -> None:
    # The error response replaces the injected `response`, so the deletion
    # travels in the error's headers.
    cleared = Response()
    delete_refresh_cookie(cleared, settings)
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
