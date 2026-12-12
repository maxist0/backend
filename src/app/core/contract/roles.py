"""The fixed role sets; a module adds permissions, never roles (ADR 0022)."""

from enum import StrEnum
from typing import Final

from app.core.contract.declarations import PermissionScope


class PlatformRole(StrEnum):
    """The operator's staff roles; the column stores the values."""

    SUPERADMIN = "superadmin"
    ADMIN = "admin"
    SUPPORT = "support"


class OrgRole(StrEnum):
    """The default roles every organization has (Roadmap M1.2)."""

    OWNER = "owner"
    ADMIN = "admin"
    MEMBER = "member"
    GUEST = "guest"


# The roles a declaration may name in `default_roles`, by scope.
SCOPE_ROLES: Final[dict[PermissionScope, frozenset[str]]] = {
    "platform": frozenset(PlatformRole),
    "organization": frozenset(OrgRole),
}
# The role of each scope that holds every permission of it, those of modules
# added later included; a declaration never names it.
ALL_PERMISSIONS_ROLE: Final[dict[PermissionScope, str]] = {
    "platform": PlatformRole.SUPERADMIN,
    "organization": OrgRole.OWNER,
}
