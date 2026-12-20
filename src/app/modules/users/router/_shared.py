"""Helpers of the users admin routes: permission names, dependencies, errors."""

from fastapi import Request

from app.core import (
    PermissionDeniedError,
    RateLimitedError,
    Unauthorized,
    rate_limit,
)
from app.modules.users.dependencies import (
    AdminIdempotent,
    by_admin_user,
    require_platform_permission,
)
from app.modules.users.errors import (
    OwnAccountError,
    PasswordChangeRequiredError,
    PlatformAccountProtectedError,
    StepUpRequiredError,
    UserNotFoundError,
)

# The platform permissions of the users admin API (`Module.permissions`).
USER_READ = "users:user.read"
USER_MANAGE = "users:user.manage"

# The admin reads: the permission only.
READ_DEPENDENCIES = [require_platform_permission(USER_READ)]
# Every admin action: a limit per admin, the sensitive permission (step-up),
# and the idempotency marker last.
ACTION_DEPENDENCIES = [
    rate_limit("users.admin_action.user", "60/minute", key=by_admin_user),
    require_platform_permission(USER_MANAGE),
    AdminIdempotent,
]

READ_ERRORS = (
    Unauthorized,
    PasswordChangeRequiredError,
    PermissionDeniedError,
    UserNotFoundError,
    422,
)
ACTION_ERRORS = (
    *READ_ERRORS,
    StepUpRequiredError,
    OwnAccountError,
    PlatformAccountProtectedError,
    RateLimitedError,
)


def client_ip(request: Request) -> str | None:
    """The admin's client address, for the audit event."""
    return request.client.host if request.client else None
