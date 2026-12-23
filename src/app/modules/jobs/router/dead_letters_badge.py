"""`GET /dead-letters/badge`: the open dead letters for the sidebar badge."""

from fastapi import APIRouter, status

from app.core import DbSession, problem_responses
from app.modules.jobs import service
from app.modules.jobs.router._shared import READ_DEPENDENCIES, READ_ERRORS
from app.modules.jobs.schemas import BadgeResponse

router = APIRouter()


@router.get(
    "/dead-letters/badge",
    status_code=status.HTTP_200_OK,
    summary="Count the open dead letters",
    dependencies=READ_DEPENDENCIES,
    responses=problem_responses(*READ_ERRORS),
)
async def get_dead_letters_badge(db: DbSession) -> BadgeResponse:
    """Return the number of open dead letters and the badge's tone.

    The admin panel polls it for the sidebar entry. Needs `jobs:job.read`.
    """
    return await service.dead_letter_badge(db)
