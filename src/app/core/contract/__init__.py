"""The module contract v2: `Module` and what a module declares (ADR 0020)."""

from app.core.contract.admin import (
    AdminContribution,
    AdminJob,
    AdminNavItem,
    admin_access,
)
from app.core.contract.declarations import (
    OWN_SUFFIX,
    AnyTask,
    Flag,
    NotificationType,
    Permission,
    PermissionScope,
    RequiredPermission,
    RuntimeSetting,
    RuntimeValue,
    Subscription,
    UserDataErase,
    UserDataExport,
    UserDataHooks,
)
from app.core.contract.module import Module
from app.core.contract.roles import (
    ALL_PERMISSIONS_ROLE,
    SCOPE_ROLES,
    OrgRole,
    PlatformRole,
)

__all__ = [
    "ALL_PERMISSIONS_ROLE",
    "OWN_SUFFIX",
    "SCOPE_ROLES",
    "AdminContribution",
    "AdminJob",
    "AdminNavItem",
    "AnyTask",
    "Flag",
    "Module",
    "NotificationType",
    "OrgRole",
    "Permission",
    "PermissionScope",
    "PlatformRole",
    "RequiredPermission",
    "RuntimeSetting",
    "RuntimeValue",
    "Subscription",
    "UserDataErase",
    "UserDataExport",
    "UserDataHooks",
    "admin_access",
]
