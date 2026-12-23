"""Task messages the admin asks for: replays, "run now" and manual starts.

Like the outbox: the request writes a `job_dispatches` row in its own
transaction, the relay (`app.relay`) sends it after the commit. Not an
outbox topic, because topics are declared by modules and the core cannot
subscribe its own task to one. See ADR 0035.
"""

import time
import uuid
from collections.abc import Mapping

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from taskiq import async_shared_broker

from app.core.database import utcnow
from app.core.jobs.models import DispatchKind, JobDispatch
from app.core.logging import get_logger
from app.core.outbox.publish import OUTBOX_CHANNEL, current_request_id
from app.core.tasks import (
    DISPATCH_ID_LABEL,
    FORCE_LABEL,
    REQUEST_ID_LABEL,
    with_deadline,
)

logger = get_logger(__name__)


async def dispatch_task(
    db: AsyncSession,
    kind: DispatchKind,
    task_name: str,
    kwargs: Mapping[str, object],
    *,
    actor_id: uuid.UUID | None,
    labels: Mapping[str, str] | None = None,
    dead_letter_id: uuid.UUID | None = None,
) -> uuid.UUID:
    """Ask for a task message in the caller's transaction; the relay sends it.

    A `run_now` passes a pause of its task. The request id of the log
    context is added unless `labels` carries one (a replay keeps the
    original's). The relay gives every message a fresh deadline.

    Args:
        db: The caller's session; the caller commits.
        kind: Replay, run now or manual start.
        task_name: A task this process has imported.
        kwargs: The task's keyword arguments as JSON types: ids and
            primitives, never personal data or secrets.
        actor_id: The admin who asked; None for the system.
        labels: Message labels to send, for a replay `REPLAY_LABELS` of the
            dead letter (its outbox message id keeps the inbox check).
        dead_letter_id: The replayed dead letter.

    Returns:
        The dispatch id.

    Raises:
        LookupError: No task of that name is known.
    """
    if async_shared_broker.find_task(task_name) is None:
        raise LookupError(f"task {task_name!r} is not known")
    message_labels = dict(labels or {})
    if kind is DispatchKind.RUN_NOW:
        message_labels[FORCE_LABEL] = "true"
    request_id = current_request_id()
    if request_id is not None:
        message_labels.setdefault(REQUEST_ID_LABEL, request_id)
    row = JobDispatch(
        id=uuid.uuid7(),
        kind=kind,
        task_name=task_name,
        kwargs=dict(kwargs),
        labels=message_labels,
        actor_id=actor_id,
        dead_letter_id=dead_letter_id,
    )
    db.add(row)
    # Wakes the relay with the commit, like `publish`.
    await db.execute(
        text("SELECT pg_notify(:channel, '')"), {"channel": OUTBOX_CHANNEL}
    )
    return row.id


async def dispatch_batch(db: AsyncSession, *, limit: int) -> int:
    """Send up to `limit` pending dispatches and mark them sent.

    One transaction, rows locked with `SKIP LOCKED` like the outbox's
    `relay_batch`; a failure rolls back and the batch goes out again, so a
    task can get a dispatch twice (at-least-once, like every message).

    Returns:
        The number of dispatches handled.
    """
    rows = (
        await db.scalars(
            select(JobDispatch)
            .where(JobDispatch.dispatched_at.is_(None))
            .order_by(JobDispatch.id)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
    ).all()
    for row in rows:
        declared = async_shared_broker.find_task(row.task_name)
        if declared is None:
            # Marked sent anyway: a removed task would block nothing, but
            # would be retried forever.
            logger.error("jobs.dispatch_unknown_task", task_name=row.task_name)
        else:
            kicker = declared.kicker()
            # A copy, as in `relay_batch`: the kicker holds the task's labels.
            kicker.labels = with_deadline(
                {**kicker.labels, **row.labels, DISPATCH_ID_LABEL: str(row.id)},
                time.time(),
            )
            await kicker.kiq(**row.kwargs)
        row.dispatched_at = utcnow()
    await db.commit()
    return len(rows)


async def relay_dispatches(
    session_factory: async_sessionmaker[AsyncSession], *, batch_size: int
) -> int:
    """Send every pending dispatch, batch by batch.

    Returns:
        The number of dispatches handled.
    """
    total = 0
    while True:
        async with session_factory() as db:
            sent = await dispatch_batch(db, limit=batch_size)
        total += sent
        if sent < batch_size:
            return total
