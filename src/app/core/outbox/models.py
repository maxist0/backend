"""The core tables of the transactional outbox: `outbox` and `inbox`.

Columns and indexes: documentation/database.md#schema-outbox-and-inbox-core.
"""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, Index, String, Uuid, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base, CreatedAt, UUIDPrimaryKey


class OutboxMessage(UUIDPrimaryKey, CreatedAt, Base):
    """A message written in the publisher's transaction, sent by the relay."""

    __tablename__ = "outbox"
    __table_args__ = (
        # The relay's scan: the unpublished rows in id (creation) order.
        Index(
            "ix_outbox_unpublished", "id", postgresql_where=text("published_at IS NULL")
        ),
        Index("ix_outbox_published_at", "published_at"),
    )

    topic: Mapped[str] = mapped_column(String(128))
    # Ids only, as strings: the subscribed tasks get them as keyword arguments.
    payload: Mapped[dict[str, str]] = mapped_column(JSONB)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # The request that published it; the relay passes it to the task's log
    # context and run record.
    request_id: Mapped[str | None] = mapped_column(String(128))


class InboxEntry(Base):
    """A message a consumer task has processed; a second delivery skips it."""

    __tablename__ = "inbox"
    __table_args__ = (Index("ix_inbox_processed_at", "processed_at"),)

    # The task name.
    consumer: Mapped[str] = mapped_column(String(200), primary_key=True)
    message_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    processed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
