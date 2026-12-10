"""A module's part of the admin control plane.

Design: documentation/roadmap.md#15-admin-control-plane, ADR 0020.
"""

from dataclasses import dataclass

from fastapi import APIRouter
from pydantic import BaseModel
from sqladmin import ModelView

from app.core.contract.declarations import AnyTask
from app.core.errors import NotFound


@dataclass(frozen=True, slots=True)
class AdminNavItem:
    """One entry of the admin sidebar.

    Attributes:
        label_key: Translation key of the label in the frontend.
        route: Route of the page in the admin SPA.
        icon: Icon name of the frontend's icon set.
        permission: The permission the admin needs to see the entry.
    """

    label_key: str
    route: str
    icon: str
    permission: str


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
        router: Admin API routes, mounted under `<API_PREFIX>/admin/<module>`.
        nav: Sidebar entries.
        views: sqladmin views of the module's tables.
        jobs: Tasks an admin may start.
        cache_prefixes: Cache key prefixes an admin may flush.
    """

    router: APIRouter | None = None
    nav: tuple[AdminNavItem, ...] = ()
    views: tuple[type[ModelView], ...] = ()
    jobs: tuple[AdminJob, ...] = ()
    cache_prefixes: tuple[str, ...] = ()


async def admin_access() -> None:
    """Guard of every module's admin routes: refuses until the admin session exists.

    The admin session, its host and its permission check come with the
    `admin` module (Roadmap M2.6); until then no admin route is reachable.

    Raises:
        NotFound: Always.
    """
    raise NotFound
