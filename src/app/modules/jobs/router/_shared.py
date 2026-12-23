"""Dependencies, error lists and helpers shared by the jobs admin routes."""

import uuid
from typing import Annotated

from fastapi import Path, Request

from app.core import (
    PermissionDeniedError,
    RateLimitedError,
    Unauthorized,
    rate_limit,
)
from app.modules.jobs.service import MANAGE, READ
from app.modules.users import (
    AdminIdempotent,
    PasswordChangeRequiredError,
    StepUpRequiredError,
    by_admin_user,
    require_platform_permission,
)

# The pages poll (overview every 5 s, tables every 15 s): a generous limit.
READ_DEPENDENCIES = [
    rate_limit("jobs.read.user", "600/minute", key=by_admin_user),
    require_platform_permission(READ),
]
# The permission before the marker: a replay skips what follows it.
WRITE_RATE_LIMIT = rate_limit("jobs.change.user", "30/minute", key=by_admin_user)
WRITE_DEPENDENCIES = [
    WRITE_RATE_LIMIT,
    require_platform_permission(MANAGE),
    AdminIdempotent,
]

READ_ERRORS = (
    Unauthorized,
    PasswordChangeRequiredError,
    PermissionDeniedError,
    422,
    RateLimitedError,
)
WRITE_ERRORS = (*READ_ERRORS, StepUpRequiredError)

# taskiq message ids are 32 hex characters; the column holds 64.
TaskId = Annotated[str, Path(min_length=1, max_length=64)]
DeadLetterId = Annotated[uuid.UUID, Path()]


def client_ip(request: Request) -> str | None:
    """The admin's client address, for the audit event."""
    return request.client.host if request.client else None
