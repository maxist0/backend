"""`GET /orgs/{org_id}/members/{user_id}/permissions/explain`: permission sources."""

import uuid
from typing import Annotated

from fastapi import APIRouter, Query, status

from app.core import (
    DbSession,
    PermissionDeniedError,
    RegistryDep,
    Unauthorized,
    problem_responses,
)
from app.modules.organizations import service
from app.modules.organizations.dependencies import require_org_permission
from app.modules.organizations.errors import (
    MemberNotFoundError,
    OrganizationNotFoundError,
    UnknownPermissionError,
)
from app.modules.organizations.models import PERMISSION_MAX_LENGTH
from app.modules.organizations.schemas import PermissionExplanation
from app.modules.users import PasswordChangeRequiredError

router = APIRouter()


@router.get(
    "/{org_id}/members/{user_id}/permissions/explain",
    status_code=status.HTTP_200_OK,
    summary="Explain a member's permission",
    dependencies=[require_org_permission("organizations:role.read")],
    responses=problem_responses(
        UnknownPermissionError,
        Unauthorized,
        PasswordChangeRequiredError,
        PermissionDeniedError,
        OrganizationNotFoundError,
        MemberNotFoundError,
        422,
    ),
)
async def explain_permission(
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    permission: Annotated[str, Query(min_length=1, max_length=PERMISSION_MAX_LENGTH)],
    db: DbSession,
    registry: RegistryDep,
) -> PermissionExplanation:
    """Say whether the member holds the permission now and list every source.

    A source is a role assigned to the member (`role`), a role of one of
    the member's groups (`group_role`, with the group), or the owner role
    (`ownership`). `via` names the role's own permissions that give it: the
    permission itself, or one that implies it. 400 `unknown_permission`;
    404 `member_not_found` for a user who is no active member.
    """
    return await service.explain_permission(db, registry, org_id, user_id, permission)
