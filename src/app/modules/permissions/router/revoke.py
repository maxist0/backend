"""`POST /assignments/{assignment_id}/revoke`: end a platform role."""

import uuid
from typing import Annotated

from fastapi import APIRouter, Body, Request, status

from app.core import (
    DbSession,
    Forbidden,
    NotFound,
    RateLimitedError,
    Unauthorized,
    problem_responses,
    rate_limit,
)
from app.modules.permissions import service
from app.modules.permissions.errors import SuperadminCliOnlyError
from app.modules.permissions.schemas import (
    PlatformRoleAssignmentResponse,
    RevokePlatformRoleAssignmentRequest,
)
from app.modules.users import (
    AdminIdempotent,
    AdminUser,
    PasswordChangeRequiredError,
    StepUpRequiredError,
    by_admin_user,
    require_platform_permission,
)

router = APIRouter()


@router.post(
    "/assignments/{assignment_id}/revoke",
    status_code=status.HTTP_200_OK,
    summary="Revoke a platform role",
    dependencies=[
        rate_limit("permissions.assign.user", "30/minute", key=by_admin_user),
        require_platform_permission("permissions:platform_role.assign"),
        AdminIdempotent,
    ],
    responses=problem_responses(
        Unauthorized,
        PasswordChangeRequiredError,
        Forbidden,
        StepUpRequiredError,
        SuperadminCliOnlyError,
        NotFound,
        422,
        RateLimitedError,
    ),
)
async def revoke_platform_role(
    assignment_id: uuid.UUID,
    body: Annotated[RevokePlatformRoleAssignmentRequest, Body()],
    request: Request,
    db: DbSession,
    current_user: AdminUser,
) -> PlatformRoleAssignmentResponse:
    """End an active assignment now, or cancel a scheduled one.

    404 `platform_role_assignment_not_found` if it is unknown, revoked or
    ended; 403 `superadmin_cli_only` for a `superadmin` assignment, which
    only the command line revokes; 403 `own_platform_role` for one's own
    assignment; 403
    `step_up_required` without a recent second factor.
    """
    return await service.revoke(
        db,
        current_user.id,
        assignment_id,
        body.reason,
        request.client.host if request.client else None,
    )
