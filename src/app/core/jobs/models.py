"""The core tables of background job tracking.

`job_runs` records every task run, `dead_letters` every message that failed
for good, `job_dispatches` the admin's replays and starts that the relay
sends, `job_pauses` the paused tasks. Design: ADR 0035.
"""

import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import (
    DateTime,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    String,
    Uuid,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.audit.models import ReasonCategory
from app.core.database import Base, CreatedAt, Timestamps, UUIDPrimaryKey, value_enum

# Long enough for every task name; `inbox.consumer` uses the same.
TASK_NAME_LENGTH = 200


class JobRunStatus(StrEnum):
    """How one run ended.

    A dead letter exists for every `failed`, `timed_out` and `dead_lettered`
    run (joined by `task_id`).
    """

    SUCCEEDED = "succeeded"
    # Failed with a transient error; a retry is scheduled.
    RETRYING = "retrying"
    FAILED = "failed"
    # Ran past its `timeout` label and was not retried again.
    TIMED_OUT = "timed_out"
    SKIPPED_DISABLED = "skipped_disabled"
    SKIPPED_PAUSED = "skipped_paused"
    # Not run: past the delivery cap or its deadline.
    DEAD_LETTERED = "dead_lettered"


class DeadLetterReason(StrEnum):
    """Why a message is a dead letter."""

    FAILED = "failed"
    RETRIES_EXHAUSTED = "retries_exhausted"
    DELIVERY_CAP = "delivery_cap"
    EXPIRED = "expired"


class DeadLetterStatus(StrEnum):
    """What became of a dead letter."""

    OPEN = "open"
    REPLAYED = "replayed"
    DISCARDED = "discarded"


class DispatchKind(StrEnum):
    """Why the admin asked for a task message."""

    REPLAY = "replay"
    RUN_NOW = "run_now"
    MANUAL = "manual"


class JobRun(UUIDPrimaryKey, Base):
    """One run of a task in a worker; never its arguments or error message."""

    __tablename__ = "job_runs"
    __table_args__ = (
        Index("ix_job_runs_task_name_started_at", "task_name", "started_at"),
        Index("ix_job_runs_status", "status"),
        Index("ix_job_runs_task_id", "task_id"),
        Index("ix_job_runs_started_at", "started_at"),
        Index("ix_job_runs_dispatch_id", "dispatch_id"),
    )

    # taskiq's message id; a retry keeps it, a replay gets a new one.
    task_id: Mapped[str] = mapped_column(String(64))
    task_name: Mapped[str] = mapped_column(String(TASK_NAME_LENGTH))
    # The module that defines the task, `core` for the core's own.
    module: Mapped[str] = mapped_column(String(64))
    status: Mapped[JobRunStatus] = mapped_column(value_enum(JobRunStatus, length=32))
    # 1 for the first run, 2 for the first retry.
    attempt: Mapped[int] = mapped_column(SmallInteger)
    # How often this attempt was delivered (a worker that died gets it
    # again); empty when the count was not available.
    delivery: Mapped[int | None] = mapped_column(Integer)
    outbox_message_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    request_id: Mapped[str | None] = mapped_column(String(128))
    # The admin's dispatch that sent the message (replay, run now, manual
    # start); no foreign key, the cleanup deletes both on the same retention.
    dispatch_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    worker_id: Mapped[str] = mapped_column(String(200))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    duration_ms: Mapped[int] = mapped_column(Integer)
    error_type: Mapped[str | None] = mapped_column(String(128))
    # Counts a task returned (`dict[str, int]`), nothing else.
    summary: Mapped[dict[str, int] | None] = mapped_column(JSONB)


class DeadLetter(UUIDPrimaryKey, Timestamps, Base):
    """A task message that failed for good, kept for a replay."""

    __tablename__ = "dead_letters"
    __table_args__ = (
        # The open count (badge) and the bulk replay of one task.
        Index(
            "ix_dead_letters_open_task_name",
            "task_name",
            postgresql_where=text("status = 'open'"),
        ),
        Index("ix_dead_letters_task_id", "task_id"),
        Index("ix_dead_letters_created_at", "created_at"),
    )

    task_id: Mapped[str] = mapped_column(String(64))
    task_name: Mapped[str] = mapped_column(String(TASK_NAME_LENGTH))
    # The message's keyword arguments: ids and primitives only (ADR 0010).
    kwargs: Mapped[dict[str, object]] = mapped_column(JSONB)
    # Only the labels in `DEAD_LETTER_LABELS`.
    labels: Mapped[dict[str, str]] = mapped_column(JSONB)
    reason: Mapped[DeadLetterReason] = mapped_column(
        value_enum(DeadLetterReason, length=32)
    )
    error_type: Mapped[str | None] = mapped_column(String(128))
    attempts: Mapped[int] = mapped_column(SmallInteger)
    status: Mapped[DeadLetterStatus] = mapped_column(
        value_enum(DeadLetterStatus, length=16),
        default=DeadLetterStatus.OPEN,
        server_default=DeadLetterStatus.OPEN.value,
    )
    # No foreign key: the core does not depend on the users module's table.
    resolved_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class JobDispatch(UUIDPrimaryKey, CreatedAt, Base):
    """A task message the admin asked for, sent by the relay after the commit."""

    __tablename__ = "job_dispatches"
    __table_args__ = (
        # The relay's scan: the rows not yet sent, in id (creation) order.
        Index(
            "ix_job_dispatches_pending",
            "id",
            postgresql_where=text("dispatched_at IS NULL"),
        ),
        Index("ix_job_dispatches_dispatched_at", "dispatched_at"),
        Index("ix_job_dispatches_dead_letter_id", "dead_letter_id"),
    )

    kind: Mapped[DispatchKind] = mapped_column(value_enum(DispatchKind, length=16))
    task_name: Mapped[str] = mapped_column(String(TASK_NAME_LENGTH))
    kwargs: Mapped[dict[str, object]] = mapped_column(JSONB)
    labels: Mapped[dict[str, str]] = mapped_column(JSONB)
    # No foreign key, like `dead_letters.resolved_by`; empty for the system.
    actor_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    # The replayed dead letter; the cleanup may delete it first.
    dead_letter_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("dead_letters.id", ondelete="SET NULL")
    )
    dispatched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class JobPause(CreatedAt, Base):
    """A paused task: its runs are skipped until the row is gone or `until` passed."""

    __tablename__ = "job_pauses"

    task_name: Mapped[str] = mapped_column(String(TASK_NAME_LENGTH), primary_key=True)
    reason_category: Mapped[ReasonCategory] = mapped_column(
        value_enum(ReasonCategory, length=32)
    )
    # Empty: paused until resumed by hand.
    until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # No foreign key, like `dead_letters.resolved_by`.
    actor_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
