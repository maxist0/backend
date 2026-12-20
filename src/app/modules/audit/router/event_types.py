"""Admin route `GET /event-types`: every registered audit event type."""

from fastapi import APIRouter, status

from app.core import RegistryDep, problem_responses
from app.modules.audit import service
from app.modules.audit.router._shared import READ_DEPENDENCIES, READ_ERRORS
from app.modules.audit.schemas import EventTypesResponse

router = APIRouter()


@router.get(
    "/event-types",
    status_code=status.HTTP_200_OK,
    summary="List the audit event types",
    dependencies=READ_DEPENDENCIES,
    responses=problem_responses(*READ_ERRORS),
)
async def list_audit_event_types(registry: RegistryDep) -> EventTypesResponse:
    """List every event type the core and the modules declare, by module.

    `failure` marks the types a module declares as failures; a
    `core.chain_verified` event is a failure only when it found problems.
    Needs `audit:event.read`.
    """
    return service.event_types(registry)
