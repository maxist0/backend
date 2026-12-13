"""`POST /invitations/lookup`: what an invitation link offers, before signing in."""

from typing import Annotated

from fastapi import APIRouter, Body, status

from app.core import DbSession, RateLimitedError, by_ip, problem_responses, rate_limit
from app.modules.organizations import service
from app.modules.organizations.errors import (
    InvitationExpiredError,
    InvitationInvalidError,
    InvitationUsedError,
)
from app.modules.organizations.schemas import (
    InvitationDetailsResponse,
    InvitationTokenRequest,
)

router = APIRouter()


@router.post(
    "/lookup",
    status_code=status.HTTP_200_OK,
    summary="Look up an invitation",
    dependencies=[
        rate_limit("organizations.invitation_lookup.ip", "30/minute", key=by_ip)
    ],
    responses=problem_responses(
        InvitationInvalidError,
        InvitationExpiredError,
        InvitationUsedError,
        422,
        RateLimitedError,
    ),
)
async def lookup_invitation(
    body: Annotated[InvitationTokenRequest, Body()], db: DbSession
) -> InvitationDetailsResponse:
    """Show who invites the holder of the token, into which organization and role.

    No sign-in needed; the token travels in the body so it stays out of
    logs. 400 with `invitation_invalid` (unknown, revoked or replaced),
    `invitation_expired` or `invitation_used`. At most 30 per minute from
    one client address and 10 per minute per token.
    """
    return await service.lookup_invitation(db, body.token)
