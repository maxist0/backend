"""The relay's work: send due outbox messages to their subscribed tasks.

The process around it is `app.relay`; see documentation/outbox.md#the-relay.
"""

import time

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.database import utcnow
from app.core.logging import get_logger
from app.core.outbox.models import OutboxMessage
from app.core.outbox.publish import MESSAGE_ID_LABEL
from app.core.registry import Registry
from app.core.tasks import REQUEST_ID_LABEL, with_deadline

logger = get_logger(__name__)


async def relay_batch(db: AsyncSession, registry: Registry, *, limit: int) -> int:
    """Send up to `limit` unpublished messages and mark them published.

    One transaction. The rows stay locked (`SKIP LOCKED` for a second relay)
    until the commit; a failure rolls the batch back and its messages go out
    again, so a subscriber can get a message twice (`already_processed`).
    Each message carries its outbox id, its request id and a deadline from
    the task's `max_age_seconds` as labels.

    Returns:
        The number of messages handled.
    """
    messages = (
        await db.scalars(
            select(OutboxMessage)
            .where(OutboxMessage.published_at.is_(None))
            .order_by(OutboxMessage.id)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
    ).all()
    for message in messages:
        subscriptions = registry.subscriptions.get(message.topic, ())
        if not subscriptions:
            # Published anyway: a topic nobody listens to never drains.
            logger.error("outbox.no_subscriber", topic=message.topic)
        for subscription in subscriptions:
            kicker = subscription.task.kicker()
            # A copy: the kicker of a shared task holds the task's own labels
            # dict (taskiq 0.13, brokers/shared_broker.py), so `with_labels`
            # would leave the id on the task for every later `kiq`.
            labels = {**kicker.labels, MESSAGE_ID_LABEL: str(message.id)}
            if message.request_id is not None:
                labels[REQUEST_ID_LABEL] = message.request_id
            kicker.labels = with_deadline(labels, time.time())
            await kicker.kiq(**message.payload)
        message.published_at = utcnow()
    await db.commit()
    return len(messages)


async def relay_pending(
    session_factory: async_sessionmaker[AsyncSession],
    registry: Registry,
    *,
    batch_size: int,
) -> int:
    """Send every unpublished message, batch by batch.

    Returns:
        The number of messages handled.
    """
    total = 0
    while True:
        async with session_factory() as db:
            sent = await relay_batch(db, registry, limit=batch_size)
        total += sent
        if sent < batch_size:
            return total


async def oldest_unpublished_age(db: AsyncSession) -> float:
    """Seconds since the oldest unpublished message was written (0 if none)."""
    oldest = await db.scalar(
        select(func.extract("epoch", func.now() - OutboxMessage.created_at))
        .where(OutboxMessage.published_at.is_(None))
        .order_by(OutboxMessage.id)
        .limit(1)
    )
    return float(oldest) if oldest is not None else 0.0


async def unpublished_count(db: AsyncSession) -> int:
    """The number of outbox messages not yet sent."""
    count = await db.scalar(
        select(func.count())
        .select_from(OutboxMessage)
        .where(OutboxMessage.published_at.is_(None))
    )
    return int(count or 0)
