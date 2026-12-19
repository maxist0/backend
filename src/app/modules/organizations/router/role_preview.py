"""`POST /orgs/{org_id}/roles/{role_id}/preview`: who gains and loses what."""

import uuid
from typing import Annotated

from fastapi import APIRouter, Body, status

from app.core import (
    DbSession,
    Page,
    Pagination,
    PermissionDeniedError,
    RateLimitedError,
    RegistryDep,
    Unauthorized,
    problem_responses,
    rate_limit,
)
from app.modules.organizations import service
from app.modules.organizations.dependencies import require_org_permission
from app.modules.organizations.errors import (
    BuiltinRoleImmutableError,
    OrganizationNotFoundError,
    RoleNotFoundError,
    UnknownPermissionError,
)
from app.modules.organizations.schemas import PreviewRoleRequest, RolePreviewItem
from app.modules.users import PasswordChangeRequiredError, by_user

router = APIRouter()


@router.post(
    "/{org_id}/roles/{role_id}/preview",
    status_code=status.HTTP_200_OK,
    summary="Preview a custom role edit",
    dependencies=[
        rate_limit("organizations.role_preview.user", "60/minute", key=by_user),
        require_org_permission("organizations:role.manage"),
    ],
    responses=problem_responses(
        UnknownPermissionError,
        Unauthorized,
        PasswordChangeRequiredError,
        PermissionDeniedError,
        BuiltinRoleImmutableError,
        OrganizationNotFoundError,
        RoleNotFoundError,
        422,
        RateLimitedError,
    ),
)
async def preview_role_edit(
    org_id: uuid.UUID,
    role_id: uuid.UUID,
    body: Annotated[PreviewRoleRequest, Body()],
    page: Pagination,
    db: DbSession,
    registry: RegistryDep,
) -> Page[RolePreviewItem]:
    """Show, for each member who holds the role now, what a new list would change.

    Directly held and group-held roles count. A member whose other roles
    cover a change gets empty lists. Changes nothing, so it carries no
    idempotency key; the list is paged over the holders.
    """
    return await service.preview_role_edit(
        db, registry, org_id, role_id, body.permissions, page
    )
