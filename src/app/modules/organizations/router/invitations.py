"""`POST` and `GET /orgs/{org_id}/invitations`: invite an address, list invitations."""

import uuid
from typing import Annotated

from fastapi import APIRouter, Body, Query, Request, status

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
from app.modules.organizations.dependencies import OrgMember, require_org_permission
from app.modules.organizations.errors import (
    InvitationConflictError,
    InvitationLimitReachedError,
    OrganizationNotFoundError,
    OwnerNotInvitableError,
    RoleExceedsOwnPermissionsError,
    RoleNotFoundError,
)
from app.modules.organizations.schemas import (
    CreateInvitationRequest,
    InvitationResponse,
)
from app.modules.users import Idempotent, PasswordChangeRequiredError, by_user

router = APIRouter()

INVITE = "organizations:member.invite"


@router.post(
    "/{org_id}/invitations",
    status_code=status.HTTP_201_CREATED,
    summary="Invite someone into an organization",
    dependencies=[
        rate_limit("organizations.invite.user", "20/hour", key=by_user),
        require_org_permission(INVITE),
        Idempotent,
    ],
    responses=problem_responses(
        OwnerNotInvitableError,
        Unauthorized,
        PasswordChangeRequiredError,
        PermissionDeniedError,
        RoleExceedsOwnPermissionsError,
        OrganizationNotFoundError,
        RoleNotFoundError,
        InvitationLimitReachedError,
        InvitationConflictError,
        422,
        RateLimitedError,
    ),
)
async def create_invitation(
    org_id: uuid.UUID,
    body: Annotated[CreateInvitationRequest, Body()],
    request: Request,
    db: DbSession,
    registry: RegistryDep,
    member: OrgMember,
) -> InvitationResponse:
    """Invite an email address into the organization with one role.

    The address gets a mail with a link; after signing in or registering
    with that address, the person accepts. A new invitation to the same
    address replaces the open one. The answer does not tell whether the
    address has an account. Any role but owner (400 `owner_not_invitable`),
    and only roles whose permissions the caller holds. At most 20 per hour
    per user and 100 per day per organization; 409
    `invitation_limit_reached` when too many are open.
    """
    return await service.create_invitation(
        db,
        registry,
        org_id,
        member.access,
        member.user_id,
        body,
        request.client.host if request.client else None,
    )


@router.get(
    "/{org_id}/invitations",
    status_code=status.HTTP_200_OK,
    summary="List the invitations of an organization",
    dependencies=[require_org_permission(INVITE)],
    responses=problem_responses(
        Unauthorized,
        PasswordChangeRequiredError,
        PermissionDeniedError,
        OrganizationNotFoundError,
        422,
    ),
)
async def list_invitations(
    org_id: uuid.UUID,
    db: DbSession,
    page: Pagination,
    *,
    include_closed: Annotated[bool, Query()] = False,
) -> Page[InvitationResponse]:
    """List the organization's invitations, newest first.

    Without `include_closed` only the open ones; with it the accepted,
    declined, revoked, replaced and expired ones too.
    """
    return await service.list_invitations(
        db, org_id, page, include_closed=include_closed
    )
