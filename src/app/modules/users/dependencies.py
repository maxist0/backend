"""FastAPI dependencies of the users module: the current user and the admin.

Restricted sessions: `documentation/authentication.md#forced-password-change`.
The admin session and the step-up: `documentation/authentication.md#admin-session`.
"""

import uuid
from collections.abc import Awaitable, Callable
from datetime import timedelta
from enum import Enum, unique
from typing import Annotated, Final

import structlog
from fastapi import Depends, Request, params
from fastapi.openapi.models import OAuth2 as OAuth2Model
from fastapi.openapi.models import OAuthFlowPassword, OAuthFlows
from fastapi.security import OAuth2PasswordBearer
from fastapi.security.utils import get_authorization_scheme_param
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import (
    DbSession,
    RegistryDep,
    RequiredPermission,
    TokenData,
    Unauthorized,
    check_platform_permission,
    decode_token,
    get_logger,
    get_settings,
    idempotent,
    utcnow,
)
from app.modules.users import crud
from app.modules.users.errors import PasswordChangeRequiredError, StepUpRequiredError
from app.modules.users.models import User

logger = get_logger(__name__)

# `amr` value (RFC 8176) of a session whose sign-in proved a second factor;
# every admin session has it.
_MULTI_FACTOR: Final = "mfa"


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


@unique
class _Refusal(Enum):
    """Why the account of a valid access token is refused; values are the details."""

    USER_NOT_FOUND = "User not found"
    DEACTIVATED = "Account is deactivated"
    LOCKED = "Account is locked"
    OUTDATED = "Invalid or expired access token"
    PASSWORD_CHANGE_REQUIRED = PasswordChangeRequiredError.detail


def _check_account(
    user: User | None,
    token_data: TokenData,
    *,
    allow_password_change: bool,
    log_outdated: bool,
) -> User | _Refusal:
    """The user of an access token if its account may act, else the refusal.

    The 401 reasons come before the 403 `PASSWORD_CHANGE_REQUIRED`, so an
    outdated token is refreshed before the client sees the restriction.

    Args:
        user: The user the token names, or None if there is none.
        token_data: The decoded token.
        allow_password_change: Admit an account with a pending forced
            password change.
        log_outdated: Log `auth.access_token_outdated` for a token older
            than the last password change.

    Returns:
        The user, or the first reason that refuses it.
    """
    if user is None:
        return _Refusal.USER_NOT_FOUND
    if not user.is_active:
        return _Refusal.DEACTIVATED
    if user.is_admin_locked():
        return _Refusal.LOCKED
    if user.password_changed_after(token_data.issued_at):
        if log_outdated:
            logger.info("auth.access_token_outdated", user_id=str(user.id))
        return _Refusal.OUTDATED
    if user.password_change_required and not allow_password_change:
        return _Refusal.PASSWORD_CHANGE_REQUIRED
    return user


async def get_current_token_data(
    token: Annotated[str, Depends(oauth2_scheme)],
) -> TokenData:
    """Decode the Bearer token of the public API and return its payload."""
    token_data = decode_token(token, audience=get_settings().JWT_AUDIENCE)
    if not token_data:
        raise Unauthorized("Invalid or expired access token")
    return token_data


async def get_admin_token_data(
    token: Annotated[str, Depends(oauth2_scheme)],
) -> TokenData:
    """Decode the Bearer token of the admin API and return its payload.

    Raises:
        Unauthorized: Not an admin access token, or its session proved no
            second factor (every admin sign-in does).
    """
    token_data = decode_token(token, audience=get_settings().admin_audience)
    if not token_data or _MULTI_FACTOR not in token_data.amr:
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
    checked = _check_account(
        user, token_data, allow_password_change=True, log_outdated=True
    )
    if isinstance(checked, _Refusal):
        raise Unauthorized(checked.value)
    # user_id only: no usernames or emails in logs.
    structlog.contextvars.bind_contextvars(user_id=str(checked.id))
    return checked


async def get_current_user(
    user: Annotated[User, Depends(get_current_user_allow_password_change)],
) -> User:
    """Return the authenticated user, unless a password change is pending.

    Raises:
        PasswordChangeRequiredError: An administrator forced a password
            change that has not happened yet.
    """
    # The 401 checks ran in the dependency above; only the 403 is left.
    if user.password_change_required:
        raise PasswordChangeRequiredError
    return user


async def get_admin_user(
    db: DbSession,
    token_data: Annotated[TokenData, Depends(get_admin_token_data)],
) -> User:
    """Return the User of an admin access token; the checks of `CurrentUser`.

    Raises:
        Unauthorized: The user is gone, deactivated or admin-locked, or the
            token predates the last password change.
        PasswordChangeRequiredError: A forced password change is pending;
            it is made in the public API.
    """
    user = await crud.get_user_by_id(db, uuid.UUID(token_data.user_id))
    checked = _check_account(
        user, token_data, allow_password_change=False, log_outdated=True
    )
    if checked is _Refusal.PASSWORD_CHANGE_REQUIRED:
        raise PasswordChangeRequiredError
    if isinstance(checked, _Refusal):
        raise Unauthorized(checked.value)
    structlog.contextvars.bind_contextvars(user_id=str(checked.id))
    return checked


async def _user_of_token(
    db: AsyncSession,
    token: str,
    *,
    admin: bool,
    allow_password_change: bool,
    log_outdated: bool,
) -> User | None:
    """Return the user of a valid access token, with the checks of `CurrentUser`.

    With `admin` the token must be one of the admin API, with the checks of
    `AdminUser`.
    """
    settings = get_settings()
    try:
        token_data = decode_token(
            token, audience=settings.admin_audience if admin else settings.JWT_AUDIENCE
        )
        if not token_data or (admin and _MULTI_FACTOR not in token_data.amr):
            return None
        user = await crud.get_user_by_id(db, uuid.UUID(token_data.user_id))
    except Exception as e:  # noqa: BLE001 - an optional user never fails the request
        logger.warning("auth.optional_auth_failed", error_type=type(e).__name__)
        return None
    checked = _check_account(
        user,
        token_data,
        allow_password_change=allow_password_change,
        log_outdated=log_outdated,
    )
    return None if isinstance(checked, _Refusal) else checked


async def get_optional_user(
    db: DbSession,
    token: Annotated[str | None, Depends(optional_oauth2_scheme)],
) -> User | None:
    """Return User if a valid token is present, None otherwise."""
    if not token:
        return None
    return await _user_of_token(
        db, token, admin=False, allow_password_change=False, log_outdated=True
    )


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
# The user of an admin access token (audience `Settings.admin_audience`,
# `mfa` in `amr`) with the account checks of `CurrentUser`; for the routes
# of a module's admin router. A token of the public API gets 401.
AdminUser = Annotated[User, Depends(get_admin_user)]
# The decoded admin access token: `sid` and `auth_time` of the admin session.
AdminToken = Annotated[TokenData, Depends(get_admin_token_data)]


def by_user(user: CurrentUser) -> str:
    """Rate-limit key of a route: the signed-in user's id.

    Resolves `CurrentUser` first, so 401 and 403 come before any counting.
    """
    return str(user.id)


def by_admin_user(user: AdminUser) -> str:
    """Rate-limit key of an admin route: the admin's user id.

    Resolves `AdminUser` first, so 401 and 403 come before any counting.
    """
    return str(user.id)


def step_up_is_recent(token_data: TokenData) -> bool:
    """Whether the token's session showed a second factor recently enough.

    Recent means within `STEP_UP_MAX_AGE_MINUTES` before now (claim
    `auth_time`); see documentation/authentication.md#step-up.
    """
    max_age = timedelta(minutes=get_settings().STEP_UP_MAX_AGE_MINUTES)
    return utcnow().timestamp() - token_data.auth_time <= max_age.total_seconds()


def require_platform_permission(permission: str) -> params.Depends:
    """Route dependency of an admin route: the admin holds a platform permission.

    Deny by default; list it before `AdminIdempotent`, so a replay is
    checked too. A `sensitive` permission also needs a recent second factor
    (step-up). `create_app()` refuses to start if `permission` is not a
    declared platform permission. See documentation/permissions.md#checking.

    Args:
        permission: A platform permission, for example
            `permissions:platform_role.read`.

    Returns:
        The dependency, for a route's `dependencies`.
    """

    async def check(
        user: AdminUser,
        token_data: AdminToken,
        db: DbSession,
        registry: RegistryDep,
    ) -> None:
        # 403 `permission_denied` first, so the step-up tells nothing to a
        # caller without the permission.
        await check_platform_permission(
            db, registry, user_id=user.id, amr=token_data.amr, permission=permission
        )
        if registry.permissions[permission].sensitive and not step_up_is_recent(
            token_data
        ):
            logger.info(
                "auth.step_up_required", user_id=str(user.id), permission=permission
            )
            raise StepUpRequiredError

    # Read by `create_app()` through `check_route_permissions`.
    check.required_permission = RequiredPermission(permission, "platform")  # ty: ignore[missing-attribute]  # a marker attribute on the function object
    return Depends(check)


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


def _idempotency_scope(
    *, admin: bool, allow_password_change: bool
) -> Callable[[Request, AsyncSession], Awaitable[str | None]]:
    """Build an idempotency scope: the signed-in user's id, else None.

    The checks of `OptionalUser` (with `admin`: of `AdminUser`), because a
    replay skips the route's user dependency; see
    `documentation/authentication.md#forced-password-change`.
    """

    async def scope(request: Request, db: DbSession) -> str | None:
        token = _bearer_token(request)
        if token is None:
            return None
        # Not logged here: on a route that requires the user, `CurrentUser`
        # refuses the same token and logs it once.
        user = await _user_of_token(
            db,
            token,
            admin=admin,
            allow_password_change=allow_password_change,
            log_outdated=False,
        )
        return str(user.id) if user is not None else None

    return scope


# Idempotency scope of a request: the signed-in user's id, else None.
idempotency_scope = _idempotency_scope(admin=False, allow_password_change=False)
# The scope of the password change, whose retry comes after the restriction
# ended: a restricted session keeps its user scope.
password_change_idempotency_scope = _idempotency_scope(
    admin=False, allow_password_change=True
)
# The scope of an admin route: the user id of an admin access token.
admin_idempotency_scope = _idempotency_scope(admin=True, allow_password_change=False)

# Marks a route as accepting `Idempotency-Key`: `dependencies=[..., Idempotent]`
# after the route's rate limits. See `app.core.idempotency`.
Idempotent = idempotent(scope=idempotency_scope)
# The marker of the routes that use `CurrentUserAllowPasswordChange`.
IdempotentAllowPasswordChange = idempotent(scope=password_change_idempotency_scope)
# The marker of the admin routes (`AdminUser`), last in `dependencies`.
AdminIdempotent = idempotent(scope=admin_idempotency_scope)
