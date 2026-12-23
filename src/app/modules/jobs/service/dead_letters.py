"""Dead letters: list, read, replay and discard.

A replay writes a `job_dispatches` row in the request's transaction; the
relay sends it after the commit with the dead letter's outbox message id,
so the task's inbox check still drops a message that did arrive. See
ADR 0035.
"""

import uuid
from collections.abc import Mapping, Sequence

from sqlalchemy.ext.asyncio import AsyncSession

from app.core import (
    REPLAY_LABELS,
    ActorType,
    DeadLetter,
    DeadLetterReason,
    DeadLetterStatus,
    DispatchKind,
    EntityLabel,
    Page,
    Pagination,
    Registry,
    dispatch_task,
    get_logger,
    record_audit,
    utcnow,
)
from app.modules.config import ChangeReason
from app.modules.jobs import crud
from app.modules.jobs.errors import (
    DeadLetterNotFoundError,
    DeadLetterNotOpenError,
    DeadLetterTaskUnknownError,
    TaskNotFoundError,
)
from app.modules.jobs.schemas import (
    BULK_REPLAY_LIMIT,
    BadgeResponse,
    BadgeTone,
    BulkReplayResponse,
    DeadLetterResponse,
)
from app.modules.jobs.service._shared import (
    AuditEventType,
    audit_reason,
    dead_letter_response,
)
from app.modules.jobs.service.catalogue import declared_tasks

logger = get_logger(__name__)


def badge_tone(count: int) -> BadgeTone:
    """The sidebar badge's tone: every open dead letter is a failure to look at."""
    return "destructive" if count > 0 else "neutral"


async def list_dead_letters(
    db: AsyncSession,
    registry: Registry,
    page: Pagination,
    *,
    status: DeadLetterStatus | None,
    task_name: str | None,
    reason: DeadLetterReason | None,
) -> Page[DeadLetterResponse]:
    """One page of dead letters, newest first.

    Args:
        db: The request's session.
        registry: The app's registry, for the tasks' modules.
        page: The route's pagination.
        status: Only dead letters in this state.
        task_name: Only this task's.
        reason: Only those of this reason.

    Returns:
        The page.
    """
    rows, next_cursor = await crud.list_dead_letters(
        db, page, status=status, task_name=task_name, reason=reason
    )
    return Page(
        items=[dead_letter_response(registry, row) for row in rows],
        next_cursor=next_cursor,
    )


async def get_dead_letter(
    db: AsyncSession, registry: Registry, dead_letter_id: uuid.UUID
) -> DeadLetterResponse:
    """One dead letter with its arguments.

    Raises:
        DeadLetterNotFoundError: No dead letter has this id.
    """
    row = await crud.get_dead_letter(db, dead_letter_id)
    if row is None:
        raise DeadLetterNotFoundError
    return dead_letter_response(registry, row)


async def dead_letter_badge(db: AsyncSession) -> BadgeResponse:
    """The open dead letters, for the sidebar badge."""
    count = await crud.open_count(db)
    return BadgeResponse(count=count, tone=badge_tone(count))


async def dead_letter_labels(
    db: AsyncSession, ids: Sequence[str]
) -> Mapping[str, EntityLabel]:
    """The task name of each existing dead letter in `ids`, as its label.

    Args:
        db: The request's session.
        ids: Dead letter ids as strings; one that is not a UUID names nothing.

    Returns:
        The label of each dead letter found, by its id in canonical form.
    """
    parsed: list[uuid.UUID] = []
    for value in ids:
        try:
            parsed.append(uuid.UUID(value))
        except ValueError:
            continue
    found = await crud.labels_of(db, parsed)
    return {
        str(key): EntityLabel(task_name, description=status.value)
        for key, (task_name, status) in found.items()
    }


async def _replay_locked(
    db: AsyncSession,
    row: DeadLetter,
    reason: ChangeReason,
    *,
    admin_id: uuid.UUID,
    ip_address: str | None,
    bulk: bool,
) -> uuid.UUID:
    """Dispatch a locked open dead letter again, mark it replayed, audit it."""
    labels = {name: row.labels[name] for name in REPLAY_LABELS if name in row.labels}
    try:
        dispatch_id = await dispatch_task(
            db,
            DispatchKind.REPLAY,
            row.task_name,
            row.kwargs,
            actor_id=admin_id,
            labels=labels,
            dead_letter_id=row.id,
        )
    except LookupError:
        raise DeadLetterTaskUnknownError from None
    row.status = DeadLetterStatus.REPLAYED
    row.resolved_by = admin_id
    row.resolved_at = utcnow()
    await record_audit(
        db,
        AuditEventType.DEAD_LETTER_REPLAYED.event_type,
        actor_type=ActorType.ADMIN,
        actor_user_id=admin_id,
        details={
            "dead_letter_id": str(row.id),
            "task_name": row.task_name,
            "dispatch_id": str(dispatch_id),
            "bulk": bulk,
        },
        ip_address=ip_address,
        reason=audit_reason(reason),
    )
    return dispatch_id


async def replay_dead_letter(
    db: AsyncSession,
    registry: Registry,
    dead_letter_id: uuid.UUID,
    reason: ChangeReason,
    *,
    admin_id: uuid.UUID,
    ip_address: str | None,
) -> DeadLetterResponse:
    """Send an open dead letter's message again.

    Args:
        db: The request's session; committed here.
        registry: The app's registry.
        dead_letter_id: The dead letter.
        reason: Why; recorded with the audit event.
        admin_id: The signed-in admin.
        ip_address: The admin's client address, for the audit event.

    Returns:
        The dead letter, now `replayed`.

    Raises:
        DeadLetterNotFoundError: No dead letter has this id.
        DeadLetterNotOpenError: It was already replayed or discarded.
        DeadLetterTaskUnknownError: Its task is no longer declared.
    """
    row = await crud.get_dead_letter(db, dead_letter_id, lock=True)
    if row is None:
        raise DeadLetterNotFoundError
    if row.status != DeadLetterStatus.OPEN:
        raise DeadLetterNotOpenError
    dispatch_id = await _replay_locked(
        db, row, reason, admin_id=admin_id, ip_address=ip_address, bulk=False
    )
    await db.commit()
    logger.info(
        "jobs.dead_letter_replayed",
        user_id=str(admin_id),
        dead_letter_id=str(row.id),
        task_name=row.task_name,
        dispatch_id=str(dispatch_id),
    )
    return dead_letter_response(registry, row)


async def replay_dead_letters_of_task(
    db: AsyncSession,
    task_name: str,
    reason: ChangeReason,
    *,
    admin_id: uuid.UUID,
    ip_address: str | None,
) -> BulkReplayResponse:
    """Send the oldest open dead letters of a task again, at most `BULK_REPLAY_LIMIT`.

    One audit event per dead letter, so each stays findable by its id.

    Args:
        db: The request's session; committed here.
        task_name: A declared task.
        reason: Why; recorded with every audit event.
        admin_id: The signed-in admin.
        ip_address: The admin's client address, for the audit events.

    Returns:
        How many were sent again.

    Raises:
        TaskNotFoundError: No task of that name is declared.
    """
    if task_name not in declared_tasks():
        raise TaskNotFoundError
    rows = await crud.lock_open_of_task(db, task_name, limit=BULK_REPLAY_LIMIT)
    for row in rows:
        await _replay_locked(
            db, row, reason, admin_id=admin_id, ip_address=ip_address, bulk=True
        )
    await db.commit()
    logger.info(
        "jobs.dead_letters_replayed",
        user_id=str(admin_id),
        task_name=task_name,
        replayed=len(rows),
    )
    return BulkReplayResponse(replayed=len(rows))


async def discard_dead_letter(
    db: AsyncSession,
    registry: Registry,
    dead_letter_id: uuid.UUID,
    reason: ChangeReason,
    *,
    admin_id: uuid.UUID,
    ip_address: str | None,
) -> DeadLetterResponse:
    """Close an open dead letter without sending it.

    Args:
        db: The request's session; committed here.
        registry: The app's registry.
        dead_letter_id: The dead letter.
        reason: Why; recorded with the audit event.
        admin_id: The signed-in admin.
        ip_address: The admin's client address, for the audit event.

    Returns:
        The dead letter, now `discarded`.

    Raises:
        DeadLetterNotFoundError: No dead letter has this id.
        DeadLetterNotOpenError: It was already replayed or discarded.
    """
    row = await crud.get_dead_letter(db, dead_letter_id, lock=True)
    if row is None:
        raise DeadLetterNotFoundError
    if row.status != DeadLetterStatus.OPEN:
        raise DeadLetterNotOpenError
    row.status = DeadLetterStatus.DISCARDED
    row.resolved_by = admin_id
    row.resolved_at = utcnow()
    await record_audit(
        db,
        AuditEventType.DEAD_LETTER_DISCARDED.event_type,
        actor_type=ActorType.ADMIN,
        actor_user_id=admin_id,
        details={"dead_letter_id": str(row.id), "task_name": row.task_name},
        ip_address=ip_address,
        reason=audit_reason(reason),
    )
    await db.commit()
    logger.info(
        "jobs.dead_letter_discarded",
        user_id=str(admin_id),
        dead_letter_id=str(row.id),
        task_name=row.task_name,
    )
    return dead_letter_response(registry, row)
