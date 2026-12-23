"""Writing to the outbox, and the inbox check of a consumer task.

Design and delivery guarantees: documentation/outbox.md, ADR 0024.
"""

import uuid

import structlog
from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from taskiq import Context

from app.core.outbox.models import InboxEntry, OutboxMessage

# The channel the relay listens on; the payload is empty, the table is the truth.
OUTBOX_CHANNEL = "outbox"
# The label that carries the outbox message id to a subscribed task.
MESSAGE_ID_LABEL = "outbox_message_id"


async def publish(db: AsyncSession, topic: str, **ids: str) -> uuid.UUID:
    """Add a message to the caller's transaction; the relay sends it after the commit.

    A rollback drops the message with the rest of the transaction. Call it
    before the commit that ends the use case, never after.

    The request id of the log context (bound by the request middleware)
    travels with the message to the task's log context.

    Args:
        db: The caller's session; the caller commits.
        topic: A topic the module declares in `Module.topics`.
        **ids: Ids as strings, never personal data or secrets: the subscribed
            tasks get them as keyword arguments.

    Returns:
        The message id.
    """
    message = OutboxMessage(
        id=uuid.uuid7(),
        topic=topic,
        payload=ids,
        request_id=current_request_id(),
    )
    db.add(message)
    # Delivered with the commit, not before; through pgBouncer too.
    await db.execute(
        text("SELECT pg_notify(:channel, '')"), {"channel": OUTBOX_CHANNEL}
    )
    return message.id


def current_request_id() -> str | None:
    """The request id bound in the log context, if any."""
    value = structlog.contextvars.get_contextvars().get("request_id")
    return str(value) if value is not None else None


def _message_id(context: Context) -> uuid.UUID | None:
    """The outbox message id of the running task, if the relay sent it."""
    value = context.message.labels.get(MESSAGE_ID_LABEL)
    return uuid.UUID(str(value)) if value is not None else None


async def already_processed(db: AsyncSession, context: Context) -> bool:
    """Whether this task has already processed the message it was sent for.

    A task the relay did not send (a direct `kiq`, a test) has no message id
    and is never skipped.
    """
    message_id = _message_id(context)
    if message_id is None:
        return False
    found = await db.scalar(
        select(InboxEntry.message_id).where(
            InboxEntry.consumer == context.message.task_name,
            InboxEntry.message_id == message_id,
        )
    )
    return found is not None


async def record_delivery(db: AsyncSession, context: Context) -> None:
    """Record that this task processed its message, and commit.

    Call it after the work succeeded, not before: a retry after a failure
    carries the same message id and must run again.
    """
    message_id = _message_id(context)
    if message_id is None:
        return
    await db.execute(
        insert(InboxEntry)
        .values(consumer=context.message.task_name, message_id=message_id)
        .on_conflict_do_nothing()
    )
    await db.commit()
