"""`GET /settings`: every declared runtime setting."""

from fastapi import APIRouter, status

from app.core import DbSession, RegistryDep, problem_responses
from app.modules.config import service
from app.modules.config.router._shared import READ_DEPENDENCIES, READ_ERRORS
from app.modules.config.schemas import SettingListResponse

router = APIRouter()


@router.get(
    "/settings",
    status_code=status.HTTP_200_OK,
    summary="List the runtime settings",
    dependencies=READ_DEPENDENCIES,
    responses=problem_responses(*READ_ERRORS),
)
async def list_settings(db: DbSession, registry: RegistryDep) -> SettingListResponse:
    """Return every runtime setting the modules declare, with its current value.

    Not paginated: the list is the modules' declarations, bounded by the
    code. Needs `config:runtime.read`.
    """
    return await service.settings_overview(db, registry)
