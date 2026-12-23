"""add job tracking: run records, dead letters, dispatches, pauses

The core tables of background job tracking (ADR 0035). `job_runs` holds one
row per task run (never arguments or error messages), `dead_letters` every
task message that failed for good with its arguments for a replay,
`job_dispatches` the replays and starts an admin asked for, which the relay
sends after the commit, and `job_pauses` the paused tasks. The partial index
`ix_dead_letters_open_task_name` serves the open count and the bulk replay,
`ix_job_dispatches_pending` the relay's scan; the time indexes serve the
daily cleanup; `ix_job_runs_dispatch_id` the runs of an admin's dispatch.
`job_dispatches.dead_letter_id` is set to NULL when the
cleanup deletes the dead letter first.

`outbox` gets the nullable column `request_id`: the request that published
a message, passed to the task's log context. A nullable column without a
default changes only the catalogue, but it takes an ACCESS EXCLUSIVE lock
for that moment, hence the `lock_timeout`.

New tables: the default privileges of `grant_app_roles` give `app_rw`
access. The downgrade drops the four tables with their rows (run history,
dead letters, pending dispatches, pauses) and the outbox column.

Revision ID: eb55e39f436b
Revises: 993d23dba3cf
Create Date: 2026-12-22 12:00:00.000000+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "eb55e39f436b"
down_revision: str | Sequence[str] | None = "993d23dba3cf"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_REASON_CATEGORIES = (
    "incident",
    "incident_resolved",
    "debugging",
    "maintenance",
    "rollout",
    "support",
    "other",
)


def _created_at() -> sa.Column[object]:
    return sa.Column(
        "created_at",
        sa.DateTime(timezone=True),
        server_default=sa.text("now()"),
        nullable=False,
    )


def upgrade() -> None:
    """Create the four job tables and add `outbox.request_id`."""
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column("outbox", sa.Column("request_id", sa.String(length=128)))

    op.create_table(
        "job_runs",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("task_id", sa.String(length=64), nullable=False),
        sa.Column("task_name", sa.String(length=200), nullable=False),
        sa.Column("module", sa.String(length=64), nullable=False),
        sa.Column(
            "status",
            sa.Enum(
                "succeeded",
                "retrying",
                "failed",
                "timed_out",
                "skipped_disabled",
                "skipped_paused",
                "dead_lettered",
                name="jobrunstatus",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column("attempt", sa.SmallInteger(), nullable=False),
        sa.Column("delivery", sa.Integer(), nullable=True),
        sa.Column("outbox_message_id", sa.Uuid(), nullable=True),
        sa.Column("request_id", sa.String(length=128), nullable=True),
        sa.Column("dispatch_id", sa.Uuid(), nullable=True),
        sa.Column("worker_id", sa.String(length=200), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("duration_ms", sa.Integer(), nullable=False),
        sa.Column("error_type", sa.String(length=128), nullable=True),
        sa.Column("summary", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_job_runs")),
    )
    op.create_index(
        "ix_job_runs_task_name_started_at", "job_runs", ["task_name", "started_at"]
    )
    op.create_index("ix_job_runs_status", "job_runs", ["status"])
    op.create_index("ix_job_runs_task_id", "job_runs", ["task_id"])
    op.create_index("ix_job_runs_started_at", "job_runs", ["started_at"])
    op.create_index("ix_job_runs_dispatch_id", "job_runs", ["dispatch_id"])

    op.create_table(
        "dead_letters",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("task_id", sa.String(length=64), nullable=False),
        sa.Column("task_name", sa.String(length=200), nullable=False),
        sa.Column("kwargs", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("labels", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "reason",
            sa.Enum(
                "failed",
                "retries_exhausted",
                "delivery_cap",
                "expired",
                name="deadletterreason",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column("error_type", sa.String(length=128), nullable=True),
        sa.Column("attempts", sa.SmallInteger(), nullable=False),
        sa.Column(
            "status",
            sa.Enum(
                "open",
                "replayed",
                "discarded",
                name="deadletterstatus",
                native_enum=False,
                create_constraint=True,
                length=16,
            ),
            server_default="open",
            nullable=False,
        ),
        sa.Column("resolved_by", sa.Uuid(), nullable=True),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        _created_at(),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_dead_letters")),
    )
    op.create_index(
        "ix_dead_letters_open_task_name",
        "dead_letters",
        ["task_name"],
        postgresql_where=sa.text("status = 'open'"),
    )
    op.create_index("ix_dead_letters_task_id", "dead_letters", ["task_id"])
    op.create_index("ix_dead_letters_created_at", "dead_letters", ["created_at"])

    op.create_table(
        "job_dispatches",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column(
            "kind",
            sa.Enum(
                "replay",
                "run_now",
                "manual",
                name="dispatchkind",
                native_enum=False,
                create_constraint=True,
                length=16,
            ),
            nullable=False,
        ),
        sa.Column("task_name", sa.String(length=200), nullable=False),
        sa.Column("kwargs", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("labels", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("actor_id", sa.Uuid(), nullable=True),
        sa.Column("dead_letter_id", sa.Uuid(), nullable=True),
        sa.Column("dispatched_at", sa.DateTime(timezone=True), nullable=True),
        _created_at(),
        sa.ForeignKeyConstraint(
            ["dead_letter_id"],
            ["dead_letters.id"],
            name=op.f("fk_job_dispatches_dead_letter_id_dead_letters"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_job_dispatches")),
    )
    op.create_index(
        "ix_job_dispatches_pending",
        "job_dispatches",
        ["id"],
        postgresql_where=sa.text("dispatched_at IS NULL"),
    )
    op.create_index(
        "ix_job_dispatches_dispatched_at", "job_dispatches", ["dispatched_at"]
    )
    op.create_index(
        "ix_job_dispatches_dead_letter_id", "job_dispatches", ["dead_letter_id"]
    )

    op.create_table(
        "job_pauses",
        sa.Column("task_name", sa.String(length=200), nullable=False),
        sa.Column(
            "reason_category",
            sa.Enum(
                *_REASON_CATEGORIES,
                name="reasoncategory",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column("until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("actor_id", sa.Uuid(), nullable=True),
        _created_at(),
        sa.PrimaryKeyConstraint("task_name", name=op.f("pk_job_pauses")),
    )


def downgrade() -> None:
    """Drop the four job tables and `outbox.request_id`."""
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_table("job_pauses")
    op.drop_index("ix_job_dispatches_dead_letter_id", table_name="job_dispatches")
    op.drop_index("ix_job_dispatches_dispatched_at", table_name="job_dispatches")
    op.drop_index(
        "ix_job_dispatches_pending",
        table_name="job_dispatches",
        postgresql_where=sa.text("dispatched_at IS NULL"),
    )
    op.drop_table("job_dispatches")
    op.drop_index("ix_dead_letters_created_at", table_name="dead_letters")
    op.drop_index("ix_dead_letters_task_id", table_name="dead_letters")
    op.drop_index(
        "ix_dead_letters_open_task_name",
        table_name="dead_letters",
        postgresql_where=sa.text("status = 'open'"),
    )
    op.drop_table("dead_letters")
    op.drop_index("ix_job_runs_dispatch_id", table_name="job_runs")
    op.drop_index("ix_job_runs_started_at", table_name="job_runs")
    op.drop_index("ix_job_runs_task_id", table_name="job_runs")
    op.drop_index("ix_job_runs_status", table_name="job_runs")
    op.drop_index("ix_job_runs_task_name_started_at", table_name="job_runs")
    op.drop_table("job_runs")
    op.drop_column("outbox", "request_id")
