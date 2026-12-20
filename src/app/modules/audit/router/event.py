"""Admin route `GET /events/{event_id}`: one event and its place in the chain."""

import uuid

from fastapi import APIRouter, status

from app.core import DbSession, RegistryDep, problem_responses
from app.modules.audit import service
from app.modules.audit.errors import AuditEventNotFoundError
from app.modules.audit.router._shared import READ_DEPENDENCIES, READ_ERRORS
from app.modules.audit.schemas import AuditEventDetail
from app.modules.users import AdminUser

router = APIRouter()


@router.get(
    "/events/{event_id}",
    status_code=status.HTTP_200_OK,
    summary="Show an audit event",
    dependencies=READ_DEPENDENCIES,
    responses=problem_responses(*READ_ERRORS, AuditEventNotFoundError),
)
async def get_audit_event(
    event_id: uuid.UUID, db: DbSession, registry: RegistryDep, admin: AdminUser
) -> AuditEventDetail:
    """Show one event with its chain columns.

    `integrity` computes the row's hash again: `ok` if it matches
    `row_hash`, `mismatch` if the row was changed after sealing, `unsealed`
    before the sealer chained it. 404 `audit_event_not_found`. Needs
    `audit:event.read`.
    """
    return await service.get_event(db, registry, admin.id, event_id)
