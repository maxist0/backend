"""The core tables of the audit trail.

Columns, privileges and the SQL functions: documentation/audit.md.
"""

import uuid
from datetime import date, datetime
from enum import StrEnum

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    String,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base, CreatedAt, value_enum

# A value in `AuditEvent.details`: flat and without personal data.
type AuditValue = str | int | bool | None


class ActorType(StrEnum):
    """Who caused an audit event; the column stores the values."""

    # The request proved control of the account: a password, a session, a
    # mailed token.
    USER = "user"
    ADMIN = "admin"
    # A job or the clock (an expired lock, a sent notice).
    SYSTEM = "system"
    # The request proved nothing: a failed login, a reset request.
    ANONYMOUS = "anonymous"
    API_KEY = "api_key"


class ReasonCategory(StrEnum):
    """Why a person made an audited change; stored in `details`, inside the hash."""

    INCIDENT = "incident"
    # The incident is over; a temporary change is taken back by hand.
    INCIDENT_RESOLVED = "incident_resolved"
    DEBUGGING = "debugging"
    MAINTENANCE = "maintenance"
    ROLLOUT = "rollout"
    # A support ticket or a customer's request.
    SUPPORT = "support"
    OTHER = "other"


# Column size of `audit_event_pii.reason`, the free text of an `AuditReason`.
AUDIT_REASON_MAX_LENGTH = 500

# The prefix of the core's own event types; no module may take this name.
CORE_EVENT_PREFIX = "core"


class CoreAuditEvent(StrEnum):
    """Event types the core writes itself, stored as `core.<value>`."""

    FLAG_CHANGED = "flag_changed"
    FLAG_OVERRIDE_CHANGED = "flag_override_changed"
    SETTING_CHANGED = "setting_changed"
    LOG_LEVEL_CHANGED = "log_level_changed"
    PLATFORM_ROLE_GRANTED = "platform_role_granted"
    PLATFORM_ROLE_REVOKED = "platform_role_revoked"
    # A verification of the chains of some days: by the sealer for each day
    # it closes, or by an admin on demand.
    CHAIN_VERIFIED = "chain_verified"
    # The sealer closed a day with a checkpoint; written before that day's
    # `chain_verified`, into the next open chain.
    CHAIN_SEALED = "chain_sealed"

    @property
    def event_type(self) -> str:
        """The stored type, `core.<value>`."""
        return f"{CORE_EVENT_PREFIX}.{self.value}"


class AuditEvent(Base):
    """One event of the trail; the sealer fills the chain columns once."""

    __tablename__ = "audit_events"
    __table_args__ = (
        # The sealer's scan: the unsealed rows in id (creation) order.
        Index("ix_audit_events_unsealed", "id", postgresql_where=text("seq IS NULL")),
        UniqueConstraint("chain", "seq", name="uq_audit_events_chain_seq"),
        Index("ix_audit_events_occurred_at", "occurred_at"),
        Index("ix_audit_events_event_type", "event_type"),
        Index("ix_audit_events_actor_pseudonym", "actor_pseudonym"),
        Index("ix_audit_events_target", "target_type", "target_ref"),
        # The admin search by organization (newest first) and by request.
        Index(
            "ix_audit_events_org_id_occurred_at",
            "org_id",
            "occurred_at",
            postgresql_where=text("org_id IS NOT NULL"),
        ),
        Index(
            "ix_audit_events_request_id",
            "request_id",
            postgresql_where=text("request_id IS NOT NULL"),
        ),
        CheckConstraint(
            "(chain IS NULL) = (seq IS NULL) "
            "AND (seq IS NULL) = (prev_hash IS NULL) "
            "AND (prev_hash IS NULL) = (row_hash IS NULL) "
            "AND (row_hash IS NULL) = (sealed_at IS NULL)",
            name="sealed_together",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    actor_type: Mapped[ActorType] = mapped_column(value_enum(ActorType, length=16))
    actor_pseudonym: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    # No foreign key until the organizations module exists (roadmap M1.2).
    org_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    # `<module>.<value>` of a type the module declares in `Module.audit_events`.
    event_type: Mapped[str] = mapped_column(String(128))
    # A user target stores its pseudonym, never the user id.
    target_type: Mapped[str | None] = mapped_column(String(32))
    target_ref: Mapped[str | None] = mapped_column(String(64))
    request_id: Mapped[str | None] = mapped_column(String(128))
    details: Mapped[dict[str, AuditValue]] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb")
    )

    # The UTC day the sealer chained the row, its place in that chain, and
    # the hashes: documentation/audit.md#the-chain.
    chain: Mapped[date | None] = mapped_column(Date)
    seq: Mapped[int | None] = mapped_column(BigInteger)
    prev_hash: Mapped[str | None] = mapped_column(String(64))
    row_hash: Mapped[str | None] = mapped_column(String(64))
    sealed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    def __str__(self) -> str:
        """Label in the admin panel."""
        return f"{self.event_type} @ {self.occurred_at}"


class AuditSubject(CreatedAt, Base):
    """The link from a pseudonym to its user; deleted with the account."""

    __tablename__ = "audit_subjects"

    # Random, not derived from the user id: without this row it names no one.
    pseudonym: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    # No foreign key: the core does not depend on the users module.
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid, unique=True)

    def __str__(self) -> str:
        """Label in the admin panel."""
        return f"AuditSubject({self.pseudonym})"


class AuditEventPii(Base):
    """Client data and reason text of an event; outside the hash, deleted early."""

    __tablename__ = "audit_event_pii"

    event_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("audit_events.id", ondelete="CASCADE"), primary_key=True
    )
    ip_address: Mapped[str | None] = mapped_column(String(45))
    user_agent: Mapped[str | None] = mapped_column(String(512))
    # The free text of an `AuditReason`; it may name people, so it is here.
    reason: Mapped[str | None] = mapped_column(String(AUDIT_REASON_MAX_LENGTH))


class AuditCheckpoint(Base):
    """The head of a closed chain (one UTC day); kept after the chain is pruned."""

    __tablename__ = "audit_checkpoints"

    chain: Mapped[date] = mapped_column(Date, primary_key=True)
    # 0 for a day without events; its head is the previous day's.
    last_seq: Mapped[int] = mapped_column(BigInteger)
    head_hash: Mapped[str] = mapped_column(String(64))
    closed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
