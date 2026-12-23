"""`GET /dead-letters/{dead_letter_id}`: one dead letter with its arguments."""

from fastapi import APIRouter, status

from app.core import DbSession, RegistryDep, problem_responses
from app.modules.jobs import service
from app.modules.jobs.errors import DeadLetterNotFoundError
from app.modules.jobs.router._shared import READ_DEPENDENCIES, READ_ERRORS, DeadLetterId
from app.modules.jobs.schemas import DeadLetterResponse

router = APIRouter()


@router.get(
    "/dead-letters/{dead_letter_id}",
    status_code=status.HTTP_200_OK,
    summary="Show one dead letter",
    dependencies=READ_DEPENDENCIES,
    responses=problem_responses(*READ_ERRORS, DeadLetterNotFoundError),
)
async def get_dead_letter(
    dead_letter_id: DeadLetterId, db: DbSession, registry: RegistryDep
) -> DeadLetterResponse:
    """Return one dead letter with its arguments (ids and primitives).

    404 `dead_letter_not_found` if there is none. Needs `jobs:job.read`.
    """
    return await service.get_dead_letter(db, registry, dead_letter_id)
