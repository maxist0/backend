"""Dependencies, error lists and helpers shared by the config admin routes."""

from typing import Annotated

from fastapi import Path, Request

from app.core import (
    PermissionDeniedError,
    RateLimitedError,
    Unauthorized,
    rate_limit,
)
from app.modules.config.service import MANAGE, READ
from app.modules.users import (
    AdminIdempotent,
    PasswordChangeRequiredError,
    StepUpRequiredError,
    by_admin_user,
    require_platform_permission,
)

READ_DEPENDENCIES = [require_platform_permission(READ)]
# The permission before the marker: a replay skips what follows it.
WRITE_DEPENDENCIES = [
    rate_limit("config.change.user", "30/minute", key=by_admin_user),
    require_platform_permission(MANAGE),
    AdminIdempotent,
]

READ_ERRORS = (Unauthorized, PasswordChangeRequiredError, PermissionDeniedError)
WRITE_ERRORS = (*READ_ERRORS, StepUpRequiredError, 422, RateLimitedError)

# Declared names are `<module>.<name>` of at most 128 characters (the
# column size of `runtime_flags.name`); module names are shorter.
FlagName = Annotated[str, Path(max_length=128)]
SettingName = Annotated[str, Path(max_length=128)]
ModuleName = Annotated[str, Path(max_length=64)]
LogTarget = Annotated[
    str, Path(max_length=128, description="`<module>`, `core` or `core.<area>`.")
]


def client_ip(request: Request) -> str | None:
    """The admin's client address, for the audit event."""
    return request.client.host if request.client else None
