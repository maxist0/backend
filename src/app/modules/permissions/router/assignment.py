"""`GET /assignments/{assignment_id}`: one platform role assignment."""

import uuid

from fastapi import APIRouter, status

from app.core import DbSession, Forbidden, Unauthorized, problem_responses
from app.modules.permissions import service
from app.modules.permissions.errors import AssignmentNotFoundError
from app.modules.permissions.schemas import PlatformRoleAssignmentResponse
from app.modules.users import PasswordChangeRequiredError, require_platform_permission

router = APIRouter()


@router.get(
    "/assignments/{assignment_id}",
    status_code=status.HTTP_200_OK,
    summary="Show a platform role assignment",
    dependencies=[require_platform_permission("permissions:platform_role.read")],
    responses=problem_responses(
        Unauthorized,
        PasswordChangeRequiredError,
        Forbidden,
        AssignmentNotFoundError,
        422,
    ),
)
async def get_platform_role_assignment(
    assignment_id: uuid.UUID, db: DbSession
) -> PlatformRoleAssignmentResponse:
    """Show one assignment in any state: active, scheduled, revoked or ended.

    The same item as the list. 404 `platform_role_assignment_not_found` if
    no assignment has this id.
    """
    return await service.get_assignment(db, assignment_id)
