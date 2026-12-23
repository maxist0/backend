"""Helpers shared by the jobs use cases: permissions, audit events, responses."""

from collections.abc import Mapping
from enum import StrEnum
from typing import Any

from app.core import (
    AuditReason,
    DeadLetter,
    JobRun,
    Registry,
)
from app.modules.config import ChangeReason
from app.modules.jobs.schemas import DeadLetterResponse, JobRunResponse

# The platform permissions of the jobs admin API (`Module.permissions`).
READ = "jobs:job.read"
MANAGE = "jobs:job.manage"

# The module of a task no module declares (`registry.task_modules`).
CORE_MODULE = "core"


class AuditEventType(StrEnum):
    """Audit event types of the jobs module (`jobs.<value>`)."""

    DEAD_LETTER_REPLAYED = "dead_letter_replayed"
    DEAD_LETTER_DISCARDED = "dead_letter_discarded"
    SCHEDULE_PAUSED = "schedule_paused"
    # By an admin, or by the system when the pause's `until` passed.
    SCHEDULE_RESUMED = "schedule_resumed"
    SCHEDULE_RUN_REQUESTED = "schedule_run_requested"
    # A manual start of an admin job.
    JOB_STARTED = "job_started"

    @property
    def event_type(self) -> str:
        """The stored type, `jobs.<value>`."""
        return f"jobs.{self.value}"


def audit_reason(reason: ChangeReason) -> AuditReason:
    """The request's reason for the audit event."""
    return AuditReason(reason.category, reason.text)


def task_module(registry: Registry, task_name: str) -> str:
    """The module that declares the task; `core` for the core's own."""
    return registry.task_modules.get(task_name, CORE_MODULE)


def cron_of(labels: Mapping[str, Any]) -> str | None:
    """The first cron expression of a task's `schedule` label; None if it has none."""
    schedule = labels.get("schedule")
    if not isinstance(schedule, list | tuple):
        return None
    for entry in schedule:
        if isinstance(entry, Mapping) and isinstance(entry.get("cron"), str):
            return str(entry["cron"])
    return None


def run_response(row: JobRun) -> JobRunResponse:
    """A run record as the API shows it."""
    return JobRunResponse.model_validate(row, from_attributes=True)


def dead_letter_response(registry: Registry, row: DeadLetter) -> DeadLetterResponse:
    """A dead letter as the API shows it, with its task's module."""
    return DeadLetterResponse(
        id=row.id,
        task_id=row.task_id,
        task_name=row.task_name,
        module=task_module(registry, row.task_name),
        kwargs=dict(row.kwargs),  # ty: ignore[invalid-argument-type]  # JSONB holds JSON values only
        labels=dict(row.labels),
        reason=row.reason,
        error_type=row.error_type,
        attempts=row.attempts,
        status=row.status,
        resolved_by=row.resolved_by,
        resolved_at=row.resolved_at,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )
