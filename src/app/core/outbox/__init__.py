"""The transactional outbox: messages written with the business change, sent after it.

Importing the package registers the `outbox` and `inbox` models and the
cleanup task. Design: ADR 0024, documentation/outbox.md.
"""

from app.core.outbox.cleanup import delete_old_messages, outbox_cleanup_task
from app.core.outbox.models import InboxEntry, OutboxMessage
from app.core.outbox.publish import (
    MESSAGE_ID_LABEL,
    OUTBOX_CHANNEL,
    already_processed,
    current_request_id,
    publish,
    record_delivery,
)
from app.core.outbox.relay import (
    oldest_unpublished_age,
    relay_batch,
    relay_pending,
    unpublished_count,
)

__all__ = [
    "MESSAGE_ID_LABEL",
    "OUTBOX_CHANNEL",
    "InboxEntry",
    "OutboxMessage",
    "already_processed",
    "current_request_id",
    "delete_old_messages",
    "oldest_unpublished_age",
    "outbox_cleanup_task",
    "publish",
    "record_delivery",
    "relay_batch",
    "relay_pending",
    "unpublished_count",
]
