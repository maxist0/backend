"""Platform roles: their assignments, the resolution and the check (ADR 0022).

Importing the package registers the table. The route dependency that uses
the check is `require_platform_permission` in `app.modules.users`, because
it needs the signed-in user. Design: documentation/permissions.md.
"""

from app.core.permissions.assign import (
    grant_platform_role,
    lock_open_assignments,
    revoke_all_platform_roles,
    revoke_platform_role,
)
from app.core.permissions.errors import (
    InvalidValidityRangeError,
    MfaRequiredError,
    PermissionDeniedError,
    PlatformRoleOverlapError,
)
from app.core.permissions.models import REASON_MAX_LENGTH, PlatformRoleAssignment
from app.core.permissions.resolve import (
    AMR_MULTI_FACTOR,
    RESOLVE_SECONDS,
    check_platform_permission,
    count_denied,
    holds_platform_role,
    platform_permissions,
    platform_roles,
)

__all__ = [
    "AMR_MULTI_FACTOR",
    "REASON_MAX_LENGTH",
    "RESOLVE_SECONDS",
    "InvalidValidityRangeError",
    "MfaRequiredError",
    "PermissionDeniedError",
    "PlatformRoleAssignment",
    "PlatformRoleOverlapError",
    "check_platform_permission",
    "count_denied",
    "grant_platform_role",
    "holds_platform_role",
    "lock_open_assignments",
    "platform_permissions",
    "platform_roles",
    "revoke_all_platform_roles",
    "revoke_platform_role",
]
