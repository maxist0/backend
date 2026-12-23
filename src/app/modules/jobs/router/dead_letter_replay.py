"""`POST /dead-letters/{dead_letter_id}/replay`: send a dead letter again."""

from typing import Annotated

from fastapi import APIRouter, Body, Request, status

from app.core import DbSession, RegistryDep, problem_responses
from app.modules.jobs import service
from app.modules.jobs.errors import (
    DeadLetterNotFoundError,
    DeadLetterNotOpenError,
    DeadLetterTaskUnknownError,
)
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
    "/dead-letters/{dead_letter_id}/replay",
    status_code=status.HTTP_200_OK,
    summary="Replay a dead letter",
    dependencies=WRITE_DEPENDENCIES,
    responses=problem_responses(
        *WRITE_ERRORS,
        DeadLetterNotFoundError,
        DeadLetterNotOpenError,
        DeadLetterTaskUnknownError,
    ),
)
async def replay_dead_letter(
    dead_letter_id: DeadLetterId,
    body: Annotated[ReasonRequest, Body()],
    request: Request,
    db: DbSession,
    registry: RegistryDep,
    admin: AdminUser,
) -> DeadLetterResponse:
    """Send the dead letter's message again and mark it `replayed`.

    The new message keeps the outbox message id, so a task that already did
    its work skips it. Recorded as `jobs.dead_letter_replayed` with the
    reason. 409 `dead_letter_not_open` if it was already replayed or
    discarded, 409 `dead_letter_task_unknown` if its task no longer exists.
    Needs `jobs:job.manage` and a recent second factor.
    """
    return await service.replay_dead_letter(
        db,
        registry,
        dead_letter_id,
        body.reason,
        admin_id=admin.id,
        ip_address=client_ip(request),
    )
