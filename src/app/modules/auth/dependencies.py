"""FastAPI dependencies of the auth module: form login and the refresh cookie."""

from typing import Annotated

import structlog
from fastapi import Depends, Request
from fastapi.security import OAuth2PasswordRequestForm

from app.core import DbSession, Settings, SettingsDep, by_ip, hit
from app.modules.auth.errors import InvalidRefreshTokenError
from app.modules.auth.service import MfaChallenge, authenticate_user
from app.modules.users import User
from app.modules.users.schemas import parse_login_name

REFRESH_COOKIE = "refresh_token"


def refresh_cookie_name(settings: Settings) -> str:
    """Name of the refresh cookie: `__Secure-refresh_token` behind https.

    Dev and the tests keep the plain name: browsers refuse `__Secure-`
    cookies on `http://localhost`.
    """
    if settings.plain_http_allowed:
        return REFRESH_COOKIE
    return f"__Secure-{REFRESH_COOKIE}"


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
    # whether the account exists; normalized as the lookup compares, so every
    # spelling of one username or address shares the count.
    parsed = parse_login_name(form_data.username)
    name = parsed.value if parsed is not None else form_data.username
    await hit(
        "auth.login.ip_username",
        "10/15 minutes",
        key=f"{by_ip(request)}\0{name.lower()}",
    )
    result = await authenticate_user(
        db, form_data.username, form_data.password, request
    )
    if isinstance(result, User):
        # Stamp every subsequent log in this request with the signed-in user.
        structlog.contextvars.bind_contextvars(user_id=str(result.id))
    return result


async def get_refresh_token_from_cookie(request: Request, settings: SettingsDep) -> str:
    """Extract the raw refresh token from the httpOnly cookie."""
    refresh_token = request.cookies.get(refresh_cookie_name(settings))
    if not refresh_token:
        raise InvalidRefreshTokenError("Refresh token missing")
    return refresh_token
