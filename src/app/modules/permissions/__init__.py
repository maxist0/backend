"""The permissions module: platform roles in the admin control plane.

The role sets, the assignment table, the resolution and the route check
are core (`app.core.permissions`, `require_platform_permission` in
`app.modules.users`), because `users` and `auth` check platform permissions
too. This module adds the admin API (grant, revoke, history, catalogue),
the sqladmin view and the `superadmin` command. See
documentation/permissions.md and ADR 0022.
"""

from app.core import AdminContribution, AdminNavItem, Module, Permission
from app.modules.permissions.admin import VIEWS
from app.modules.permissions.router import admin_router, router

READ = "permissions:platform_role.read"
ASSIGN = "permissions:platform_role.assign"

# No kill switch: switching it off must not hide who holds which role.
module = Module(
    name="permissions",
    router=router,
    can_disable=False,
    permissions=(
        Permission(
            name=READ,
            scope="platform",
            description="See platform roles, their history and the catalogue",
            default_roles=("admin", "support"),
        ),
        Permission(
            name=ASSIGN,
            scope="platform",
            description="Grant and revoke platform roles",
            implies=(READ,),
            sensitive=True,
        ),
    ),
    admin=AdminContribution(
        router=admin_router,
        nav=(
            AdminNavItem(
                label_key="admin.permissions.platform_roles",
                route="/admin/permissions/platform-roles",
                icon="shield",
                permission=READ,
            ),
        ),
        views=VIEWS,
    ),
)

__all__ = ["module"]
