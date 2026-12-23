"""`POST /dead-letters/{dead_letter_id}/discard`: close a dead letter unsent."""

from typing import Annotated

from fastapi import APIRouter, Body, Request, status

from app.core import DbSession, RegistryDep, problem_responses
from app.modules.jobs import service
from app.modules.jobs.errors import DeadLetterNotFoundError, DeadLetterNotOpenError
from app.modules.jobs.router._shared import (
    WRITE_DEPENDENCIES,
    WRITE_ERRORS,
    DeadLetterId,
    client_ip,
)
from app.modules.jobs.schemas import DeadLetterResponse, ReasonRequest
from app.modules.users import AdminUser

router = APIRouter()


@router.post(
    "/dead-letters/{dead_letter_id}/discard",
    status_code=status.HTTP_200_OK,
    summary="Discard a dead letter",
    dependencies=WRITE_DEPENDENCIES,
    responses=problem_responses(
        *WRITE_ERRORS, DeadLetterNotFoundError, DeadLetterNotOpenError
    ),
)
async def discard_dead_letter(
    dead_letter_id: DeadLetterId,
    body: Annotated[ReasonRequest, Body()],
    request: Request,
    db: DbSession,
    registry: RegistryDep,
    admin: AdminUser,
) -> DeadLetterResponse:
    """Close the dead letter without sending it and mark it `discarded`.

    Recorded as `jobs.dead_letter_discarded` with the reason. 409
    `dead_letter_not_open` if it was already replayed or discarded. Needs
    `jobs:job.manage` and a recent second factor.
    """
    return await service.discard_dead_letter(
        db,
        registry,
        dead_letter_id,
        body.reason,
        admin_id=admin.id,
        ip_address=client_ip(request),
    )
