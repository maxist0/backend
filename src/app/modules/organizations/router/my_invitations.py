"""`GET /invitations`: the open invitations to my verified address."""

from fastapi import APIRouter, status

from app.core import DbSession, Page, Pagination, Unauthorized, problem_responses
from app.modules.organizations import service
from app.modules.organizations.errors import EmailNotVerifiedError
from app.modules.organizations.schemas import InvitationDetailsResponse
from app.modules.users import CurrentUser, PasswordChangeRequiredError

router = APIRouter()


@router.get(
    "",
    status_code=status.HTTP_200_OK,
    summary="List my invitations",
    responses=problem_responses(
        Unauthorized, PasswordChangeRequiredError, EmailNotVerifiedError, 422
    ),
)
async def list_my_invitations(
    db: DbSession, current_user: CurrentUser, page: Pagination
) -> Page[InvitationDetailsResponse]:
    """List the open invitations to the caller's address, newest first.

    Needs a verified address (403 `email_not_verified`): the address is
    what binds an invitation to an account. Accept or decline them by id.
    """
    return await service.list_my_invitations(db, current_user, page)
