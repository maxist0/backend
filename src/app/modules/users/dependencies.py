"""FastAPI dependencies of the users module: the current user.

Restricted sessions: `documentation/authentication.md#forced-password-change`.
"""

import uuid
from typing import Annotated

import structlog
from fastapi import Depends, Request
from fastapi.openapi.models import OAuth2 as OAuth2Model
from fastapi.openapi.models import OAuthFlowPassword, OAuthFlows
from fastapi.security import OAuth2PasswordBearer
from fastapi.security.utils import get_authorization_scheme_param
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import (
    DbSession,
    TokenData,
    Unauthorized,
    decode_token,
    get_logger,
    get_settings,
    idempotent,
)
from app.modules.users import crud
from app.modules.users.errors import PasswordChangeRequiredError
from app.modules.users.models import User

logger = get_logger(__name__)


class _PasswordBearer(OAuth2PasswordBearer):
    """Bearer scheme whose Swagger token URLs follow `API_PREFIX`.

    FastAPI reads `model` only while it builds the OpenAPI document
    (`fastapi/openapi/utils.py`), when the settings exist.
    """

    def __init__(self, *, auto_error: bool) -> None:
        super().__init__(
            tokenUrl="/auth/login",
            scheme_name="OAuth2PasswordBearer",
            auto_error=auto_error,
        )

    @property
    def model(self) -> OAuth2Model:
        prefix = get_settings().API_PREFIX
        password = OAuthFlowPassword(
            tokenUrl=f"{prefix}/auth/login", refreshUrl=f"{prefix}/auth/refresh"
        )
        return OAuth2Model(flows=OAuthFlows(password=password))

    @model.setter
    def model(self, value: object) -> None:
        """Ignore the model `OAuth2PasswordBearer.__init__` assigns."""


oauth2_scheme = _PasswordBearer(auto_error=True)
optional_oauth2_scheme = _PasswordBearer(auto_error=False)


async def get_current_token_data(
    token: Annotated[str, Depends(oauth2_scheme)],
) -> TokenData:
    """Decode the Bearer token and return its payload."""
    token_data = decode_token(token)
    if not token_data:
        raise Unauthorized("Invalid or expired access token")
    return token_data


async def get_current_user_allow_password_change(
    db: DbSession,
    token_data: Annotated[TokenData, Depends(get_current_token_data)],
) -> User:
    """Return the User of the bearer token, also with a pending password change.

    Raises:
        Unauthorized: The user is gone, deactivated or admin-locked, or the
            token predates the last password change.
    """
    user = await crud.get_user_by_id(db, uuid.UUID(token_data.user_id))
    if user is None:
        raise Unauthorized("User not found")
    if not user.is_active:
        raise Unauthorized("Account is deactivated")
    if user.is_admin_locked():
        raise Unauthorized("Account is locked")
    if user.password_changed_after(token_data.issued_at):
        logger.info("auth.access_token_outdated", user_id=str(user.id))
        raise Unauthorized("Invalid or expired access token")
    # user_id only: no usernames or emails in logs.
    structlog.contextvars.bind_contextvars(user_id=str(user.id))
    return user


async def get_current_user(
    user: Annotated[User, Depends(get_current_user_allow_password_change)],
) -> User:
    """Return the authenticated user, unless a password change is pending.

    A refused token is a 401 before it is a 403.

    Raises:
        PasswordChangeRequiredError: An administrator forced a password
            change that has not happened yet.
    """
    if user.password_change_required:
        raise PasswordChangeRequiredError()
    return user


async def get_optional_user(
    db: DbSession,
    token: Annotated[str | None, Depends(optional_oauth2_scheme)],
) -> User | None:
    """Return User if a valid token is present, None otherwise."""
    if not token:
        return None
    return await _user_of_token(db, token, log_outdated=True)


async def _user_of_token(
    db: AsyncSession,
    token: str,
    *,
    log_outdated: bool,
    allow_password_change: bool = False,
) -> User | None:
    """Return the user of a valid access token, with the checks of `CurrentUser`.

    A pending password change counts as no user unless `allow_password_change`.
    """
    try:
        token_data = decode_token(token)
        if not token_data:
            return None
        user = await crud.get_user_by_id(db, uuid.UUID(token_data.user_id))
    except Exception as e:  # noqa: BLE001 - an optional user never fails the request
        logger.warning("auth.optional_auth_failed", error_type=type(e).__name__)
        return None
    if user is None or not user.is_active or user.is_admin_locked():
        return None
    if user.password_changed_after(token_data.issued_at):
        if log_outdated:
            logger.info("auth.access_token_outdated", user_id=str(user.id))
        return None
    if user.password_change_required and not allow_password_change:
        return None
    return user


# The authenticated, active, not admin-locked user; 401 otherwise, and 403
# `password_change_required` while a forced password change is pending.
CurrentUser = Annotated[User, Depends(get_current_user)]
# `CurrentUser` without the 403: only for the routes a restricted session
# may use (the profile, the password change, signing out).
CurrentUserAllowPasswordChange = Annotated[
    User, Depends(get_current_user_allow_password_change)
]
# The user of a valid bearer token, or None without one; None as well while
# a forced password change is pending.
OptionalUser = Annotated[User | None, Depends(get_optional_user)]


def by_user(user: CurrentUser) -> str:
    """Rate-limit key of a route: the signed-in user's id.

    Resolves `CurrentUser` first, so 401 and 403 come before any counting.
    """
    return str(user.id)


def by_user_allow_password_change(user: CurrentUserAllowPasswordChange) -> str:
    """`by_user` for the password change, which a restricted session may use."""
    return str(user.id)


def _bearer_token(request: Request) -> str | None:
    """Return the bearer token, read like the OAuth2 scheme reads it.

    Not through the scheme: it would mark every idempotent route as secured
    in OpenAPI.
    """
    scheme, token = get_authorization_scheme_param(request.headers.get("Authorization"))
    if scheme.lower() != "bearer" or not token:
        return None
    return token


async def idempotency_scope(request: Request, db: DbSession) -> str | None:
    """Idempotency scope of a request: the signed-in user's id, else None.

    The checks of `OptionalUser`: a replay skips the route's `CurrentUser`.
    See `documentation/authentication.md#forced-password-change`.
    """
    token = _bearer_token(request)
    if token is None:
        return None
    # Not logged here: on a route that requires the user, `CurrentUser`
    # refuses the same token and logs it once.
    user = await _user_of_token(db, token, log_outdated=False)
    return str(user.id) if user is not None else None


async def password_change_idempotency_scope(
    request: Request, db: DbSession
) -> str | None:
    """`idempotency_scope` that keeps a restricted session in its user scope.

    For the password change, whose retry comes after the restriction ended.
    """
    token = _bearer_token(request)
    if token is None:
        return None
    user = await _user_of_token(
        db, token, log_outdated=False, allow_password_change=True
    )
    return str(user.id) if user is not None else None


# Marks a route as accepting `Idempotency-Key`: `dependencies=[..., Idempotent]`
# after the route's rate limits. See `app.core.idempotency`.
Idempotent = idempotent(scope=idempotency_scope)
# The marker of the routes that use `CurrentUserAllowPasswordChange`.
IdempotentAllowPasswordChange = idempotent(scope=password_change_idempotency_scope)
