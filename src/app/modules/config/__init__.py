"""The config module: runtime log levels, kill switches, flags and settings.

The primitives are core (`app.core.log_levels`, `app.core.runtime`): they
check, audit, store and announce every change, and the CLI uses them too.
This module adds the admin API and its two pages, where every change needs
`config:runtime.manage`, a recent second factor and a reason, and the public
`GET /config` with the flags and settings marked public. See
documentation/runtime-config.md#the-admin-api and ADR 0029.
"""

from app.core import (
    AdminContribution,
    AdminNavItem,
    Module,
    Permission,
    RuntimeSetting,
)
from app.modules.config.router import admin_router, router
from app.modules.config.schemas import ChangeReason
from app.modules.config.service import (
    FRONTEND_ANALYTICS_ENABLED,
    FRONTEND_LOG_LEVEL,
    MANAGE,
    READ,
)

# No kill switch: switching it off would take away the switches themselves.
# It writes no audit events of its own: the core records each change
# (`core.log_level_changed`, `core.flag_changed`, ...).
module = Module(
    name="config",
    router=router,
    can_disable=False,
    permissions=(
        Permission(
            name=READ,
            scope="platform",
            description="See the modules, log levels, kill switches, flags and "
            "runtime settings",
            default_roles=("admin", "support"),
        ),
        Permission(
            name=MANAGE,
            scope="platform",
            description="Change log levels, kill switches, flags and runtime settings",
            implies=(READ,),
            sensitive=True,
            default_roles=("admin",),
        ),
    ),
    runtime_settings=(
        RuntimeSetting(
            name=FRONTEND_ANALYTICS_ENABLED,
            description="The frontend loads its analytics. Public: the frontend "
            "reads it before sign-in from GET /config.",
            default=False,
            public=True,
        ),
        RuntimeSetting(
            name=FRONTEND_LOG_LEVEL,
            description="Lowest level the frontend writes to the browser console "
            "and its error reporting; silent writes nothing. Public: read from "
            "GET /config.",
            default="warn",
            public=True,
            choices=("debug", "info", "warn", "error", "silent"),
        ),
    ),
    admin=AdminContribution(
        router=admin_router,
        nav=(
            AdminNavItem(
                label_key="admin.config.modules",
                route="/admin/config/modules",
                icon="power",
                permission=READ,
            ),
            AdminNavItem(
                label_key="admin.config.flags",
                route="/admin/config/flags",
                icon="toggle-left",
                permission=READ,
            ),
        ),
    ),
)

__all__ = ["ChangeReason", "module"]
