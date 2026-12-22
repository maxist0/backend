"""`GET /modules`: every module with its kill switch and log level."""

from fastapi import APIRouter, status

from app.core import DbSession, RedisDep, RegistryDep, problem_responses
from app.modules.config import service
from app.modules.config.router._shared import READ_DEPENDENCIES, READ_ERRORS
from app.modules.config.schemas import ModulesResponse

router = APIRouter()


@router.get(
    "/modules",
    status_code=status.HTTP_200_OK,
    summary="List the modules with their kill switches and log levels",
    dependencies=READ_DEPENDENCIES,
    responses=problem_responses(*READ_ERRORS),
)
async def list_modules(
    db: DbSession, client: RedisDep, registry: RegistryDep
) -> ModulesResponse:
    """Return every module in the order of `MODULES`, then the core's log targets.

    Each module shows its kill switch (`null` for a module that cannot be
    switched off) and its log level. While the Redis server of the log
    levels is unreachable, `log_levels_available` is false and the log
    levels are left out; the kill switches are still shown. Needs
    `config:runtime.read`.
    """
    return await service.modules_overview(db, client, registry)
