"""Use case of the admin module: the manifest of the admin panel."""

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.core import Registry, module_enabled, platform_permissions
from app.modules.admin.admin import TOOLS
from app.modules.admin.schemas import (
    AdminManifestResponse,
    AdminNavItemResponse,
    AdminToolResponse,
)

# Gates `tools`; declared in the module (`app.modules.admin`).
TOOL_READ = "admin:tool.read"


async def admin_manifest(
    db: AsyncSession, registry: Registry, user_id: uuid.UUID
) -> AdminManifestResponse:
    """The active modules, the sidebar entries and the tools the caller may see.

    Permissions are read from PostgreSQL on every call, never cached.

    Args:
        db: The request's session.
        registry: The app's registry.
        user_id: The signed-in admin.

    Returns:
        The manifest, in `MODULES` order.
    """
    held = await platform_permissions(db, user_id, registry)
    active = [module for module in registry.modules if module_enabled(module.name)]
    nav = [
        AdminNavItemResponse(
            label_key=item.label_key,
            route=item.route,
            icon=item.icon,
            permission=item.permission,
            badge=item.badge,
        )
        for module in active
        if module.admin is not None
        for item in module.admin.nav
        if item.permission in held
    ]
    tools = (
        [
            AdminToolResponse(
                key=tool.key, label=tool.label, url=tool.url, icon=tool.icon
            )
            for tool in TOOLS
        ]
        if TOOL_READ in held
        else []
    )
    return AdminManifestResponse(
        modules=[module.name for module in active], nav=nav, tools=tools
    )
