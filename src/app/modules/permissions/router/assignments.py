"""`GET` and `POST /assignments`: list and grant platform roles."""

import uuid
from typing import Annotated

from fastapi import APIRouter, Body, Query, Request, status

from app.core import (
    Conflict,
    DbSession,
    Forbidden,
    NotFound,
    Page,
    Pagination,
    PlatformRole,
    RateLimitedError,
    Unauthorized,
    problem_responses,
    rate_limit,
)
from app.modules.permissions import service
from app.modules.permissions.schemas import (
    CreatePlatformRoleAssignmentRequest,
    PlatformRoleAssignmentResponse,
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


@router.get(
    "/assignments",
    status_code=status.HTTP_200_OK,
    summary="List platform role assignments",
    dependencies=[require_platform_permission("permissions:platform_role.read")],
    responses=problem_responses(
        Unauthorized, PasswordChangeRequiredError, Forbidden, 422
    ),
)
async def list_platform_role_assignments(
    *,
    db: DbSession,
    page: Pagination,
    user_id: Annotated[uuid.UUID | None, Query()] = None,
    role: Annotated[PlatformRole | None, Query()] = None,
    include_closed: Annotated[bool, Query()] = False,
) -> Page[PlatformRoleAssignmentResponse]:
    """List platform role assignments, newest first.

    Without `include_closed` only active and scheduled ones; with it the
    revoked and ended ones too, which is the history.
    """
    return await service.list_assignments(
        db, page, user_id=user_id, role=role, include_closed=include_closed
    )


@router.post(
    "/assignments",
    status_code=status.HTTP_201_CREATED,
    summary="Grant a platform role",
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
        NotFound,
        Conflict,
        400,
        422,
        RateLimitedError,
    ),
)
async def grant_platform_role(
    body: Annotated[CreatePlatformRoleAssignmentRequest, Body()],
    request: Request,
    db: DbSession,
    current_user: AdminUser,
) -> PlatformRoleAssignmentResponse:
    """Give a user a platform role from `starts_at` (default now) to `ends_at`.

    Only `admin` and `support`: `superadmin` is granted only with the command
    line, so it is a 422 here.

    The user needs an active, verified account with a second factor (409
    `platform_role_not_eligible`); 409 `platform_role_overlap` if they hold
    the role in that range already; 400 `invalid_validity_range` if the end
    is not after the start; 403 `own_platform_role` for one's own account;
    404 `user_not_found`. A sensitive permission: 403 `step_up_required`
    unless the session showed a second factor within
    `STEP_UP_MAX_AGE_MINUTES` (`POST /admin/auth/step-up`).
    """
    return await service.grant(
        db,
        current_user.id,
        body,
        request.client.host if request.client else None,
    )
