"""`POST /orgs/{org_id}/invitations/{invitation_id}/revoke`: withdraw an invitation."""

import uuid

from fastapi import APIRouter, Request, status

from app.core import (
    DbSession,
    PermissionDeniedError,
    RateLimitedError,
    Unauthorized,
    problem_responses,
    rate_limit,
)
from app.modules.organizations import service
from app.modules.organizations.dependencies import OrgMember, require_org_permission
from app.modules.organizations.errors import (
    InvitationNotFoundError,
    OrganizationNotFoundError,
)
from app.modules.organizations.schemas import InvitationResponse
from app.modules.users import Idempotent, PasswordChangeRequiredError, by_user

router = APIRouter()


@router.post(
    "/{org_id}/invitations/{invitation_id}/revoke",
    status_code=status.HTTP_200_OK,
    summary="Revoke an invitation",
    dependencies=[
        rate_limit("organizations.invite_revoke.user", "30/minute", key=by_user),
        require_org_permission("organizations:member.invite"),
        Idempotent,
    ],
    responses=problem_responses(
        Unauthorized,
        PasswordChangeRequiredError,
        PermissionDeniedError,
        OrganizationNotFoundError,
        InvitationNotFoundError,
        422,
        RateLimitedError,
    ),
)
async def revoke_invitation(
    org_id: uuid.UUID,
    invitation_id: uuid.UUID,
    request: Request,
    db: DbSession,
    member: OrgMember,
) -> InvitationResponse:
    """End an invitation; its link answers `invitation_invalid` from now on.

    404 `invitation_not_found` if it is unknown or ended already.
    """
    return await service.revoke_invitation(
        db,
        org_id,
        member.user_id,
        invitation_id,
        request.client.host if request.client else None,
    )
