"""Manual starts of the admin jobs the modules declare (`AdminContribution.jobs`)."""

import uuid

from fastapi.exceptions import RequestValidationError
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import (
    ActorType,
    DispatchKind,
    Registry,
    dispatch_task,
    get_logger,
    record_audit,
)
from app.modules.jobs.schemas import DispatchAcceptedResponse, StartAdminJobRequest
from app.modules.jobs.service._shared import AuditEventType, audit_reason
from app.modules.jobs.service.catalogue import find_admin_job

logger = get_logger(__name__)


async def start_admin_job(
    db: AsyncSession,
    registry: Registry,
    name: str,
    body: StartAdminJobRequest,
    *,
    admin_id: uuid.UUID,
    ip_address: str | None,
) -> DispatchAcceptedResponse:
    """Start a declared admin job with parameters its params model accepts.

    The job's own permission is checked by the route before this call. The
    parameters go into the dispatch only, never into the audit event (they
    may name people).

    Args:
        db: The request's session; committed here.
        registry: The app's registry.
        name: The job's task name.
        body: The parameters and the reason.
        admin_id: The signed-in admin.
        ip_address: The admin's client address, for the audit event.

    Returns:
        The dispatch the relay sends after the commit.

    Raises:
        AdminJobNotFoundError: No module declares the job.
        RequestValidationError: The parameters do not fit the params model;
            a 422 at `body.params.<name>`.
    """
    job = find_admin_job(registry, name)
    try:
        params = job.params.model_validate(body.params)
    except ValidationError as exc:
        raise RequestValidationError(
            [
                {**error, "loc": ("body", "params", *error["loc"])}
                for error in exc.errors(include_url=False, include_input=False)
            ]
        ) from None
    dispatch_id = await dispatch_task(
        db,
        DispatchKind.MANUAL,
        name,
        params.model_dump(mode="json"),
        actor_id=admin_id,
    )
    await record_audit(
        db,
        AuditEventType.JOB_STARTED.event_type,
        actor_type=ActorType.ADMIN,
        actor_user_id=admin_id,
        details={"task_name": name, "dispatch_id": str(dispatch_id)},
        ip_address=ip_address,
        reason=audit_reason(body.reason),
    )
    await db.commit()
    logger.info(
        "jobs.job_started",
        user_id=str(admin_id),
        task_name=name,
        dispatch_id=str(dispatch_id),
    )
    return DispatchAcceptedResponse(dispatch_id=dispatch_id)
