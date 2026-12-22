"""`GET /flags`: every declared feature flag."""

from fastapi import APIRouter, status

from app.core import DbSession, RegistryDep, problem_responses
from app.modules.config import service
from app.modules.config.router._shared import READ_DEPENDENCIES, READ_ERRORS
from app.modules.config.schemas import FlagListResponse

router = APIRouter()


@router.get(
    "/flags",
    status_code=status.HTTP_200_OK,
    summary="List the feature flags",
    dependencies=READ_DEPENDENCIES,
    responses=problem_responses(*READ_ERRORS),
)
async def list_flags(db: DbSession, registry: RegistryDep) -> FlagListResponse:
    """Return every flag the modules declare, with its current global value.

    Not paginated: the list is the modules' declarations, bounded by the
    code. Kill switches are left out; `GET /modules` shows them. Needs
    `config:runtime.read`.
    """
    return await service.flags_overview(db, registry)
