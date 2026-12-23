"""Request and response models of the jobs admin API."""

import uuid
from datetime import datetime, timedelta
from typing import Annotated, Literal

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    StringConstraints,
    field_validator,
)

from app.core import (
    DeadLetterReason,
    DeadLetterStatus,
    DispatchKind,
    JobRunStatus,
    ReasonCategory,
    utcnow,
)
from app.modules.config import ChangeReason

# The column size of `job_runs.task_name` and the other task name columns.
TASK_NAME_MAX_LENGTH = 200
# The most dead letters one bulk replay sends; a larger backlog takes
# several calls, so one request stays a bounded transaction.
BULK_REPLAY_LIMIT = 100
# The furthest end of a pause; a longer one is a pause until resumed.
PAUSE_MAX_DAYS = 365
# The most parameters a manual start takes; params models are small.
ADMIN_JOB_MAX_PARAMS = 50

TaskName = Annotated[
    str, StringConstraints(min_length=1, max_length=TASK_NAME_MAX_LENGTH)
]

type BadgeTone = Literal["neutral", "primary", "success", "warning", "destructive"]


class ReasonRequest(BaseModel):
    """An action that needs nothing but its reason."""

    model_config = ConfigDict(extra="forbid")

    reason: ChangeReason


class BulkReplayRequest(BaseModel):
    """Replay the open dead letters of one task."""

    model_config = ConfigDict(extra="forbid")

    task_name: TaskName
    reason: ChangeReason


class PauseScheduleRequest(BaseModel):
    """Skip a scheduled task's runs until resumed, or until `until`."""

    model_config = ConfigDict(extra="forbid")

    until: AwareDatetime | None = Field(
        default=None,
        description="RFC 3339 with an offset, in the future and at most 365 days "
        "ahead; the pause ends on its own then. Omitted or `null`: until resumed.",
    )
    reason: ChangeReason

    @field_validator("until")
    @classmethod
    def _until_in_range(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        now = utcnow()
        if value <= now:
            raise ValueError("must be in the future")
        if value > now + timedelta(days=PAUSE_MAX_DAYS):
            raise ValueError(f"must be at most {PAUSE_MAX_DAYS} days ahead")
        return value


class StartAdminJobRequest(BaseModel):
    """Start a manual job with its parameters."""

    model_config = ConfigDict(extra="forbid")

    params: dict[str, JsonValue] = Field(
        default_factory=dict[str, JsonValue],
        max_length=ADMIN_JOB_MAX_PARAMS,
        description="Checked against the job's `params_schema`; a mismatch is a "
        "422 at `body.params.<name>`.",
    )
    reason: ChangeReason


class JobRunResponse(BaseModel):
    """One run of a task in a worker; never its arguments or error message."""

    id: uuid.UUID
    task_id: str = Field(
        description="taskiq's message id; every attempt of a message shares it."
    )
    task_name: str
    module: str = Field(description="The module that defines the task; `core`.")
    status: JobRunStatus
    attempt: int = Field(description="1 for the first run, 2 for the first retry.")
    delivery: int | None = Field(
        description="How often this attempt was delivered (a worker that died "
        "gets it again); `null`: unknown."
    )
    outbox_message_id: uuid.UUID | None
    request_id: str | None = Field(description="The request that caused the message.")
    dispatch_id: uuid.UUID | None = Field(
        description="The admin's replay or start that sent the message "
        "(`GET /dispatches/{dispatch_id}`); `null` for normal work."
    )
    worker_id: str
    started_at: datetime
    finished_at: datetime
    duration_ms: int
    error_type: str | None = Field(
        description="The exception's class name of a failure, never its message."
    )
    summary: dict[str, int] | None = Field(
        description="Counts the task returned; `null`: it returned none."
    )


class DeadLetterResponse(BaseModel):
    """A task message that failed for good, kept for a replay."""

    id: uuid.UUID
    task_id: str
    task_name: str
    module: str = Field(description="The module that defines the task; `core`.")
    kwargs: dict[str, JsonValue] = Field(
        description="The message's arguments: ids and primitives only."
    )
    labels: dict[str, str] = Field(
        description="The kept labels: outbox message id, request id, deadline."
    )
    reason: DeadLetterReason
    error_type: str | None
    attempts: int
    status: DeadLetterStatus
    resolved_by: uuid.UUID | None = Field(
        description="The admin who replayed or discarded it."
    )
    resolved_at: datetime | None
    created_at: datetime
    updated_at: datetime


class JobMessageResponse(BaseModel):
    """Every attempt of one task message, and its dead letter."""

    task_id: str
    runs: list[JobRunResponse] = Field(description="Oldest first; at most 100.")
    dead_letter: DeadLetterResponse | None


class BadgeResponse(BaseModel):
    """What the sidebar entry shows."""

    count: int = Field(description="Open dead letters; 0 hides the badge.")
    tone: BadgeTone


class BulkReplayResponse(BaseModel):
    """The outcome of a bulk replay."""

    replayed: int = Field(
        description="Dead letters sent again; at most 100. Call again while it "
        "is 100 to replay the rest."
    )


class DispatchAcceptedResponse(BaseModel):
    """A task message the relay sends after the commit."""

    dispatch_id: uuid.UUID


class DispatchResponse(BaseModel):
    """A replay, "run now" or manual start an admin asked for, and its runs."""

    id: uuid.UUID
    kind: DispatchKind
    task_name: str
    dead_letter_id: uuid.UUID | None = Field(
        description="The replayed dead letter; `null` for other kinds or after "
        "the cleanup deleted it."
    )
    created_at: datetime
    dispatched_at: datetime | None = Field(
        description="When the relay sent the message; `null`: not yet sent."
    )
    runs: list[JobRunResponse] = Field(
        description="The runs of the message it sent, oldest first; at most 100."
    )


class QueueResponse(BaseModel):
    """The task stream and the waiting retries."""

    length: int = Field(description="Entries in the stream, waiting and in flight.")
    in_flight: int = Field(description="Delivered, not yet acknowledged.")
    oldest_idle_seconds: float = Field(
        description="How long the oldest in-flight entry waits for its "
        "acknowledgement; 0 when none is in flight."
    )
    retries_waiting: int
    next_retry_at: datetime | None = Field(
        description="The minute the next retry is due; `null`: none waits."
    )


class OutboxResponse(BaseModel):
    """The outbox messages the relay has not yet sent."""

    unpublished: int
    oldest_age_seconds: float = Field(description="0 when none waits.")


class ThroughputBucket(BaseModel):
    """The finished runs of one hour."""

    hour: datetime = Field(description="Start of the hour, UTC.")
    succeeded: int
    failed: int = Field(
        description="Runs that ended in `failed`, `timed_out` or `dead_lettered`."
    )


class RunningTaskResponse(BaseModel):
    """A task a worker process runs right now."""

    task_name: str
    started_at: datetime


class WorkerResponse(BaseModel):
    """A live worker process as its presence reports it."""

    id: str
    host: str
    pid: int
    version: str
    started_at: datetime | None
    running: list[RunningTaskResponse]
    processed: int
    failed: int


class SchedulerInstanceResponse(BaseModel):
    """A live scheduler process."""

    id: str
    last_tick_at: datetime


class SchedulerResponse(BaseModel):
    """The scheduler processes."""

    instances: list[SchedulerInstanceResponse]
    warning: bool = Field(
        description="More than one scheduler runs; exactly one must (scheduled "
        "tasks run once per instance)."
    )


class JobsOverviewResponse(BaseModel):
    """The state of the background work at a glance."""

    state_available: bool = Field(
        description="`false`: the broker's Redis is unreachable; `queue`, "
        "`workers` and `scheduler` are null, the rest comes from PostgreSQL."
    )
    queue: QueueResponse | None
    outbox: OutboxResponse
    dead_letters_open: int
    failure_rate_24h: float = Field(
        description="0 to 1: failed runs among the finished runs of the last 24 "
        "hours (retries and skipped runs left out); 0 without runs."
    )
    throughput: list[ThroughputBucket] = Field(
        description="The last 24 hours, oldest first, one entry per hour."
    )
    workers: list[WorkerResponse] | None
    scheduler: SchedulerResponse | None


class SchedulePauseResponse(BaseModel):
    """A scheduled task's pause."""

    until: datetime | None = Field(description="`null`: until resumed.")
    reason_category: ReasonCategory
    actor_id: uuid.UUID | None = Field(description="The admin who paused it.")
    created_at: datetime


class ScheduleResponse(BaseModel):
    """A task that runs on a cron schedule."""

    task_name: str
    module: str
    cron: str = Field(description="Five-field cron expression in UTC.")
    next_runs: list[datetime] = Field(
        description="The next three times, UTC, whether paused or not; fewer if "
        "the expression matches less often within 8 days."
    )
    last_run: JobRunResponse | None
    pause: SchedulePauseResponse | None = Field(description="`null`: not paused.")
    pausable: bool = Field(
        description="`false`: the task cannot be paused (it ends the expired "
        "pauses of the others)."
    )


class TaskLabelsResponse(BaseModel):
    """The labels of a task that change how it runs."""

    retry: bool = Field(description="A transient error is retried.")
    timeout: float | None = Field(description="Seconds a run may take.")
    max_age: float | None = Field(
        description="Seconds a message may wait after it was sent."
    )
    cron: str | None = Field(description="`null`: not scheduled.")


class TaskStatsResponse(BaseModel):
    """A task's runs in a period."""

    runs: int = Field(description="Every run, retries and skipped runs included.")
    failure_rate: float = Field(
        description="0 to 1: failed runs among the finished runs; 0 without runs."
    )
    p50_ms: int | None = Field(description="Median duration of the runs that ran.")
    p95_ms: int | None
    last_success_at: datetime | None
    last_failure_at: datetime | None


class TaskResponse(BaseModel):
    """A task declared in this deployment."""

    task_name: str
    module: str = Field(description="The module that defines it; `core`.")
    labels: TaskLabelsResponse
    topics: list[str] = Field(description="Outbox topics it runs for.")
    kill_switch_on: bool = Field(
        description="The module is switched on, so the task runs; `false`: its "
        "runs are skipped. Always `true` for modules without a kill switch."
    )
    stats_24h: TaskStatsResponse
    stats_7d: TaskStatsResponse


class AdminJobResponse(BaseModel):
    """A task an admin may start by hand."""

    name: str = Field(description="The task's name; the path of its start route.")
    module: str
    label_key: str = Field(description="Translation key of the label.")
    permission: str = Field(
        description="The platform permission a start needs besides `jobs:job.manage`."
    )
    params_schema: dict[str, JsonValue] = Field(
        description="JSON Schema of the parameters."
    )
