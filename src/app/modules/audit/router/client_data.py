"""Admin route `GET /events/{event_id}/client-data`: IP, user agent, reason text."""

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
    """Show the client IP address, user agent and reason text stored with an event.

    The reason text is the free text an admin gave for a change (its
    category is in the event's `details` as `reason_category`); it may name
    people, so it is kept with the client data.

    Personal data: needs `audit:pii.read`, a sensitive permission, so 403
    `step_up_required` unless the session showed a second factor recently.
    404 `audit_client_data_not_found` when none is stored: it is deleted
    after `AUDIT_PII_RETENTION_DAYS`. Needs `audit:event.read` too. Every
    answer with data is recorded as the audit event `audit.client_data_read`.
    """
    return await service.get_client_data(
        db, admin.id, event_id, request.client.host if request.client else None
    )
