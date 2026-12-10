"""The core's own table: `idempotency_keys`.

Columns and indexes: documentation/database.md#schema-idempotency_keys-core.
"""

from sqlalchemy import (
    CheckConstraint,
    Index,
    LargeBinary,
    SmallInteger,
    String,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base, CreatedAt, UUIDPrimaryKey


class IdempotencyKey(UUIDPrimaryKey, CreatedAt, Base):
    """A used idempotency key and, once known, the response to replay."""

    __tablename__ = "idempotency_keys"
    __table_args__ = (
        UniqueConstraint("scope", "key"),
        Index("ix_idempotency_keys_created_at", "created_at"),
        CheckConstraint(
            "response_status BETWEEN 100 AND 599", name="response_status_range"
        ),
        CheckConstraint(
            "(response_status IS NULL) = (response_headers IS NULL) "
            "AND (response_status IS NULL) = (response_body IS NULL)",
            name="response_complete",
        ),
    )

    # `user:<uuid>` or `route:<METHOD> <path template>`.
    scope: Mapped[str] = mapped_column(String(300))
    key: Mapped[str] = mapped_column(String(255))
    # HMAC-SHA256 of the request; see `request_fingerprint`.
    fingerprint: Mapped[bytes] = mapped_column(LargeBinary)
    response_status: Mapped[int | None] = mapped_column(SmallInteger)
    # `[[name, value], ...]` of the headers a replay repeats (`replayed_headers`).
    response_headers: Mapped[list[list[str]] | None] = mapped_column(JSONB)
    response_body: Mapped[bytes | None] = mapped_column(LargeBinary)
