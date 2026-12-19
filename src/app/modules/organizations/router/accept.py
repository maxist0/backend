"""`POST /invitations/accept` and `/invitations/{invitation_id}/accept`: join."""

import uuid
from typing import Annotated

from fastapi import APIRouter, Body, Request, status

from app.core import (
    DbSession,
    RateLimitedError,
    Unauthorized,
    by_ip,
    problem_responses,
    rate_limit,
)
from app.modules.organizations import service
from app.modules.organizations.errors import (
    AlreadyMemberError,
    EmailNotVerifiedError,
    InvitationEmailMismatchError,
    InvitationExpiredError,
    InvitationInvalidError,
    InvitationNotFoundError,
    InvitationUsedError,
    RoleLimitReachedError,
)
from app.modules.organizations.schemas import (
    InvitationTokenRequest,
    MyOrganizationResponse,
)
from app.modules.users import (
    CurrentUser,
    Idempotent,
    PasswordChangeRequiredError,
    by_user,
)

router = APIRouter()


@router.post(
    "/accept",
    status_code=status.HTTP_200_OK,
    summary="Accept an invitation by its link",
    dependencies=[
        rate_limit("organizations.invitation_accept.ip", "30/minute", key=by_ip),
        rate_limit("organizations.invitation_accept.user", "10/minute", key=by_user),
        Idempotent,
    ],
    responses=problem_responses(
        InvitationInvalidError,
        InvitationExpiredError,
        InvitationUsedError,
        Unauthorized,
        PasswordChangeRequiredError,
        InvitationEmailMismatchError,
        AlreadyMemberError,
        RoleLimitReachedError,
        422,
        RateLimitedError,
    ),
)
async def accept_invitation_by_token(
    body: Annotated[InvitationTokenRequest, Body()],
    request: Request,
    db: DbSession,
    current_user: CurrentUser,
) -> MyOrganizationResponse:
    """Join the organization with the invitation's role, using the link's token.

    Only the account with the invited address may accept (409
    `invitation_email_mismatch`). An unverified address is verified on the
    way: the link proves control of the mailbox. 409 `already_member` and
    `role_limit_reached` (the role has as many holders as it allows) leave
    the invitation open. 400 with `invitation_invalid`,
    `invitation_expired` or `invitation_used` as for the lookup.
    """
    return await service.accept_invitation_by_token(
        db,
        current_user,
        body.token,
        request.client.host if request.client else None,
    )


@router.post(
    "/{invitation_id}/accept",
    status_code=status.HTTP_200_OK,
    summary="Accept one of my invitations",
    dependencies=[
        rate_limit("organizations.invitation_answer.user", "30/minute", key=by_user),
        Idempotent,
    ],
    responses=problem_responses(
        InvitationExpiredError,
        Unauthorized,
        PasswordChangeRequiredError,
        EmailNotVerifiedError,
        InvitationNotFoundError,
        AlreadyMemberError,
        RoleLimitReachedError,
        422,
        RateLimitedError,
    ),
)
async def accept_invitation(
    invitation_id: uuid.UUID,
    request: Request,
    db: DbSession,
    current_user: CurrentUser,
) -> MyOrganizationResponse:
    """Join the organization of an invitation to the caller's verified address.

    403 `email_not_verified` while the address is unverified; 404
    `invitation_not_found` if it is not addressed to the caller or ended;
    400 `invitation_expired`; 409 `already_member`, `role_limit_reached`.
    """
    return await service.accept_invitation(
        db,
        current_user,
        invitation_id,
        request.client.host if request.client else None,
    )
