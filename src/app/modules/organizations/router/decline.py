"""`POST /invitations/{invitation_id}/decline`: say no to an invitation."""

import uuid

from fastapi import APIRouter, Request, Response, status

from app.core import (
    DbSession,
    RateLimitedError,
    Unauthorized,
    problem_responses,
    rate_limit,
)
from app.modules.organizations import service
from app.modules.organizations.errors import (
    EmailNotVerifiedError,
    InvitationExpiredError,
    InvitationNotFoundError,
)
from app.modules.users import (
    CurrentUser,
    Idempotent,
    PasswordChangeRequiredError,
    by_user,
)

router = APIRouter()


@router.post(
    "/{invitation_id}/decline",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    summary="Decline one of my invitations",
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
        422,
        RateLimitedError,
    ),
)
async def decline_invitation(
    invitation_id: uuid.UUID,
    request: Request,
    db: DbSession,
    current_user: CurrentUser,
) -> None:
    """Decline an invitation to the caller's verified address; its link stops working.

    403 `email_not_verified` while the address is unverified; 404
    `invitation_not_found` if it is not addressed to the caller or ended;
    400 `invitation_expired`.
    """
    await service.decline_invitation(
        db,
        current_user,
        invitation_id,
        request.client.host if request.client else None,
    )
