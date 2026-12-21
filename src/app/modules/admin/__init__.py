"""The admin module: the manifest the admin panel builds its sidebar from.

It aggregates what the other modules declare (their admin sidebar entries)
and the external tools of `TOOLS` (`admin.py`), filtered by the caller's
platform permissions. See ADR 0021.
"""

from app.core import AdminContribution, AdminNavItem, Module, Permission
from app.modules.admin.router import admin_router, router
from app.modules.admin.service import TOOL_READ

DASHBOARD_READ = "admin:dashboard.read"

# No kill switch: without the manifest the admin panel cannot be used.
module = Module(
    name="admin",
    router=router,
    can_disable=False,
    permissions=(
        Permission(
            name=DASHBOARD_READ,
            scope="platform",
            description="See the admin overview",
            default_roles=("admin", "support"),
        ),
        Permission(
            name=TOOL_READ,
            scope="platform",
            description="See and open the external admin tools",
            default_roles=("admin",),
        ),
    ),
    admin=AdminContribution(
        router=admin_router,
        nav=(
            AdminNavItem(
                label_key="admin.admin.overview",
                route="/admin",
                icon="layout-dashboard",
                permission=DASHBOARD_READ,
            ),
            AdminNavItem(
                label_key="admin.admin.integrations",
                route="/admin/integrations",
                icon="layout-dashboard",
                permission=TOOL_READ,
            ),
        ),
    ),
)

__all__ = ["module"]
