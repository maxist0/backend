"""FastAPI dependencies of the auth module: form logins and the refresh cookies."""

from typing import Annotated

import structlog
from fastapi import Depends, Request
from fastapi.security import OAuth2PasswordRequestForm

from app.core import DbSession, Settings, SettingsDep, by_ip, hit
from app.modules.auth.errors import InvalidRefreshTokenError
from app.modules.auth.service import (
    MfaChallenge,
    authenticate_admin,
    authenticate_user,
)
from app.modules.users import User
from app.modules.users.schemas import parse_login_name

REFRESH_COOKIE = "refresh_token"
ADMIN_REFRESH_COOKIE = "admin_refresh_token"


def refresh_cookie_name(settings: Settings) -> str:
    """Name of the refresh cookie: `__Secure-refresh_token` behind https.

    Dev and the tests keep the plain name: browsers refuse `__Secure-`
    cookies on `http://localhost`.
    """
    if settings.plain_http_allowed:
        return REFRESH_COOKIE
    return f"__Secure-{REFRESH_COOKIE}"


def admin_refresh_cookie_name(settings: Settings) -> str:
    """Name of the admin session's refresh cookie, like `refresh_cookie_name`."""
    if settings.plain_http_allowed:
        return ADMIN_REFRESH_COOKIE
    return f"__Secure-{ADMIN_REFRESH_COOKIE}"


def _login_name_key(request: Request, submitted: str) -> str:
    """Rate-limit key of a login name: the client address and the normalized name.

    Normalized as the lookup compares, so every spelling of one username or
    address shares the count.
    """
    parsed = parse_login_name(submitted)
    name = parsed.value if parsed is not None else submitted
    return f"{by_ip(request)}\0{name.lower()}"


async def authenticate_form_user(
    request: Request,
    db: DbSession,
    form_data: Annotated[OAuth2PasswordRequestForm, Depends()],
) -> User | MfaChallenge:
    """Authenticate via the OAuth2 password form (`/auth/login`, Swagger).

    Returns the user, or the MFA challenge if the account has MFA.

    Raises:
        RateLimitedError: More than 10 attempts in 15 minutes for this
            username from this client address.
    """
    # Before any lookup, admission slot or Argon2, so the count is the same
    # whether the account exists.
    await hit(
        "auth.login.ip_username",
        "10/15 minutes",
        key=_login_name_key(request, form_data.username),
    )
    result = await authenticate_user(
        db, form_data.username, form_data.password, request
    )
    if isinstance(result, User):
        # Stamp every subsequent log in this request with the signed-in user.
        structlog.contextvars.bind_contextvars(user_id=str(result.id))
    return result


async def authenticate_admin_form_user(
    request: Request,
    db: DbSession,
    form_data: Annotated[OAuth2PasswordRequestForm, Depends()],
) -> MfaChallenge:
    """The password step of the admin sign-in, from the OAuth2 password form.

    Raises:
        RateLimitedError: More than 10 attempts in 15 minutes for this
            login name from this client address.
    """
    # Counted like the public login, in its own policy.
    await hit(
        "auth.admin_login.ip_username",
        "10/15 minutes",
        key=_login_name_key(request, form_data.username),
    )
    return await authenticate_admin(db, form_data.username, form_data.password, request)


async def get_refresh_token_from_cookie(request: Request, settings: SettingsDep) -> str:
    """Extract the raw refresh token from the httpOnly cookie."""
    refresh_token = request.cookies.get(refresh_cookie_name(settings))
    if not refresh_token:
        raise InvalidRefreshTokenError("Refresh token missing")
    return refresh_token


async def get_admin_refresh_token_from_cookie(
    request: Request, settings: SettingsDep
) -> str:
    """Extract the raw refresh token of the admin session from its cookie."""
    refresh_token = request.cookies.get(admin_refresh_cookie_name(settings))
    if not refresh_token:
        raise InvalidRefreshTokenError("Refresh token missing")
    return refresh_token
