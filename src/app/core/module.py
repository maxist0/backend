"""The module contract: how a feature package plugs into the app.

`module = Module(...)` in the package `__init__`, listed once in
`app.modules.MODULES`; see documentation/modules.md.
"""

from dataclasses import dataclass
from types import ModuleType

from fastapi import APIRouter
from sqladmin import ModelView


@dataclass(frozen=True, slots=True)
class Module:
    """A feature module.

    Attributes:
        name: Unique module name, for example `auth`.
        router: The module's router. It carries its own `prefix` and `tags`;
            module resources use `APIRouter(lifespan=...)`.
        models: The module's ORM models module. Importing it registers the
            tables on `Base.metadata`.
        tasks: The module's taskiq tasks module (tasks declared with
            `app.core.task`).
        admin_views: sqladmin `ModelView` classes for the admin panel.
    """

    name: str
    router: APIRouter
    models: ModuleType | None = None
    tasks: ModuleType | None = None
    admin_views: tuple[type[ModelView], ...] = ()
