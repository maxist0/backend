"""Helpers of the organizations admin routes: dependencies and errors."""

from app.core import PermissionDeniedError, RateLimitedError, Unauthorized, rate_limit
from app.modules.users import (
    PasswordChangeRequiredError,
    by_admin_user,
    require_platform_permission,
)

# The platform permission of the admin lookup (`Module.permissions`).
ORGANIZATION_ADMIN_READ = "organizations:organization.read"

# Every admin read: a generous limit per admin (the filter searches as the
# admin types), then the permission.
ADMIN_READ_DEPENDENCIES = [
    rate_limit("organizations.admin_read.user", "300/minute", key=by_admin_user),
    require_platform_permission(ORGANIZATION_ADMIN_READ),
]
ADMIN_READ_ERRORS = (
    Unauthorized,
    PasswordChangeRequiredError,
    PermissionDeniedError,
    422,
    RateLimitedError,
)
