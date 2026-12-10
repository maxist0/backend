"""The module contract v2: `Module` and what a module declares (ADR 0020)."""

from app.core.contract.admin import (
    AdminContribution,
    AdminJob,
    AdminNavItem,
    admin_access,
)
from app.core.contract.declarations import (
    AnyTask,
    Flag,
    NotificationType,
    Permission,
    PermissionScope,
    RuntimeSetting,
    RuntimeValue,
    Subscription,
    UserDataErase,
    UserDataExport,
    UserDataHooks,
)
from app.core.contract.module import Module

__all__ = [
    "AdminContribution",
    "AdminJob",
    "AdminNavItem",
    "AnyTask",
    "Flag",
    "Module",
    "NotificationType",
    "Permission",
    "PermissionScope",
    "RuntimeSetting",
    "RuntimeValue",
    "Subscription",
    "UserDataErase",
    "UserDataExport",
    "UserDataHooks",
    "admin_access",
]
