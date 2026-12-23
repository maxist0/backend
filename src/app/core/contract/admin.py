"""A module's part of the admin control plane.

Design: documentation/roadmap.md#15-admin-control-plane, ADR 0020, ADR 0021.
"""

from dataclasses import dataclass

from fastapi import APIRouter, Request
from fastapi.security.utils import get_authorization_scheme_param
from pydantic import BaseModel
from sqladmin import ModelView

from app.core.config import get_settings
from app.core.contract.declarations import AnyTask
from app.core.errors import Unauthorized
from app.core.security import decode_token


@dataclass(frozen=True, slots=True)
class AdminNavItem:
    """One entry of the admin sidebar.

    Attributes:
        label_key: Translation key of the label in the frontend.
        route: Route of the page in the admin SPA.
        icon: Icon name of the frontend's icon set.
        permission: The permission the admin needs to see the entry.
        badge: Path of a GET route of the module's admin router, relative
            to `API_PREFIX` (`/admin/jobs/dead-letters/badge`), that answers
            `{count, tone}`; the shell polls it with the entry's permission
            and shows the count. Checked by `build_registry`.
    """

    label_key: str
    route: str
    icon: str
    permission: str
    badge: str | None = None


@dataclass(frozen=True, slots=True)
class AdminJob:
    """A task an admin may start by hand.

    Attributes:
        task: The task.
        params: Validates the arguments the admin enters.
        permission: The permission the admin needs to start it.
        label_key: Translation key of the label in the frontend.
    """

    task: AnyTask
    params: type[BaseModel]
    permission: str
    label_key: str


@dataclass(frozen=True, slots=True)
class AdminContribution:
    """Everything a module adds to the admin control plane.

    Attributes:
        router: Admin API routes, mounted under `<API_PREFIX>/admin/<module>`
            behind `admin_access`.
        sign_in_router: Routes that start or end an admin session (sign-in,
            refresh, sign-out), mounted under the same prefix without
            `admin_access`; only the `auth` module has them.
        nav: Sidebar entries.
        views: sqladmin views of the module's tables.
        jobs: Tasks an admin may start.
        cache_prefixes: Cache key prefixes an admin may flush.
    """

    router: APIRouter | None = None
    sign_in_router: APIRouter | None = None
    nav: tuple[AdminNavItem, ...] = ()
    views: tuple[type[ModelView], ...] = ()
    jobs: tuple[AdminJob, ...] = ()
    cache_prefixes: tuple[str, ...] = ()


async def admin_access(request: Request) -> None:
    """Guard of every module's admin routes: a valid admin access token.

    The first line of the admin API: it checks the bearer token's signature,
    expiry and the admin audience (`Settings.admin_audience`), so a token of
    the public API never reaches an admin route. The account and the
    permission are checked by each route (`AdminUser`,
    `require_platform_permission` in `app.modules.users`). See
    documentation/authentication.md#admin-session.

    Raises:
        Unauthorized: No bearer token, or not a valid admin access token.
    """
    scheme, token = get_authorization_scheme_param(request.headers.get("Authorization"))
    if scheme.lower() != "bearer" or not token:
        raise Unauthorized("Not authenticated")
    if decode_token(token, audience=get_settings().admin_audience) is None:
        raise Unauthorized("Invalid or expired access token")
