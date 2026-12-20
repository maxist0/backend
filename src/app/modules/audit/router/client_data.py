"""Admin route `GET /events/{event_id}/client-data`: IP address and user agent."""

import uuid

from fastapi import APIRouter, Request, status

from app.core import DbSession, problem_responses
from app.modules.audit import service
from app.modules.audit.errors import ClientDataNotFoundError
from app.modules.audit.router._shared import READ_DEPENDENCIES, READ_ERRORS
from app.modules.audit.schemas import ClientDataResponse
from app.modules.users import (
    AdminUser,
    StepUpRequiredError,
    require_platform_permission,
)

router = APIRouter()


@router.get(
    "/events/{event_id}/client-data",
    status_code=status.HTTP_200_OK,
    summary="Show the client data of an audit event",
    dependencies=[*READ_DEPENDENCIES, require_platform_permission(service.PII_READ)],
    responses=problem_responses(
        *READ_ERRORS, StepUpRequiredError, ClientDataNotFoundError
    ),
)
async def get_audit_client_data(
    event_id: uuid.UUID, request: Request, db: DbSession, admin: AdminUser
) -> ClientDataResponse:
    """Show the client IP address and user agent stored with an event.

    Personal data: needs `audit:pii.read`, a sensitive permission, so 403
    `step_up_required` unless the session showed a second factor recently.
    404 `audit_client_data_not_found` when none is stored: it is deleted
    after `AUDIT_PII_RETENTION_DAYS`. Needs `audit:event.read` too. Every
    answer with data is recorded as the audit event `audit.client_data_read`.
    """
    return await service.get_client_data(
        db, admin.id, event_id, request.client.host if request.client else None
    )
