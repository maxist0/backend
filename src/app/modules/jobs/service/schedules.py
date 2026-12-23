"""Scheduled tasks: the list, pause, resume and "run now".

A pause is a `job_pauses` row; every process reloads its snapshot after
`announce_pauses_changed()`, and the worker skips the task's runs
(`skipped_paused`) unless a run carries the force label of "run now". A
pause past its `until` stops counting at once; the periodic task
`jobs.end_expired_pauses` deletes it and records its end. See ADR 0035.
"""

import uuid
from collections.abc import Mapping
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from app.core import (
    ActorType,
    DispatchKind,
    JobPause,
    JobRun,
    Registry,
    announce_pauses_changed,
    dispatch_task,
    end_expired_pauses,
    get_logger,
    record_audit,
    utcnow,
)
from app.modules.config import ChangeReason
from app.modules.jobs import crud
from app.modules.jobs.errors import (
    ScheduleNotFoundError,
    ScheduleNotPausableError,
    ScheduleNotPausedError,
)
from app.modules.jobs.schemas import (
    DispatchAcceptedResponse,
    PauseScheduleRequest,
    SchedulePauseResponse,
    ScheduleResponse,
)
from app.modules.jobs.service._shared import (
    AuditEventType,
    audit_reason,
    cron_of,
    run_response,
    task_module,
)
from app.modules.jobs.service.catalogue import declared_tasks, next_runs

logger = get_logger(__name__)

# The module's own cron (`tasks.py`): paused, it could not end the pauses of
# the others or record their ends.
UNPAUSABLE_TASKS = frozenset({"jobs.end_expired_pauses"})


def scheduled_tasks() -> dict[str, str]:
    """Every declared task with a cron schedule, to its expression."""
    result: dict[str, str] = {}
    for name, labels in declared_tasks().items():
        cron = cron_of(labels)
        if cron is not None:
            result[name] = cron
    return result


def _schedule(
    registry: Registry,
    task_name: str,
    cron: str,
    *,
    last_run: JobRun | None,
    pause: JobPause | None,
    now: datetime,
) -> ScheduleResponse:
    return ScheduleResponse(
        task_name=task_name,
        module=task_module(registry, task_name),
        cron=cron,
        next_runs=next_runs(cron, now),
        last_run=None if last_run is None else run_response(last_run),
        pausable=task_name not in UNPAUSABLE_TASKS,
        pause=None
        if pause is None
        else SchedulePauseResponse(
            until=pause.until,
            reason_category=pause.reason_category,
            actor_id=pause.actor_id,
            created_at=pause.created_at,
        ),
    )


async def list_schedules(
    db: AsyncSession, registry: Registry
) -> list[ScheduleResponse]:
    """Every scheduled task with its next runs, last run and active pause.

    Args:
        db: The request's session.
        registry: The app's registry.

    Returns:
        The schedules, sorted by task name.
    """
    crons = scheduled_tasks()
    last = await crud.last_runs(db, crons.keys())
    pauses = await crud.active_pauses(db)
    now = utcnow()
    return [
        _schedule(
            registry,
            name,
            cron,
            last_run=last.get(name),
            pause=pauses.get(name),
            now=now,
        )
        for name, cron in sorted(crons.items())
    ]


async def _schedule_of(
    db: AsyncSession, registry: Registry, task_name: str, crons: Mapping[str, str]
) -> ScheduleResponse:
    last = await crud.last_runs(db, [task_name])
    return _schedule(
        registry,
        task_name,
        crons[task_name],
        last_run=last.get(task_name),
        pause=await crud.active_pause(db, task_name),
        now=utcnow(),
    )


def _cron_tasks_with(task_name: str) -> dict[str, str]:
    crons = scheduled_tasks()
    if task_name not in crons:
        raise ScheduleNotFoundError
    return crons


async def pause_schedule(
    db: AsyncSession,
    registry: Registry,
    task_name: str,
    body: PauseScheduleRequest,
    *,
    admin_id: uuid.UUID,
    ip_address: str | None,
) -> ScheduleResponse:
    """Pause a scheduled task, or replace its pause, in every process.

    Args:
        db: The request's session; committed here.
        registry: The app's registry.
        task_name: A task with a cron schedule.
        body: The optional end and the reason.
        admin_id: The signed-in admin.
        ip_address: The admin's client address, for the audit event.

    Returns:
        The schedule with its pause.

    Raises:
        ScheduleNotFoundError: No scheduled task has this name.
        ScheduleNotPausableError: The task cannot be paused.
    """
    crons = _cron_tasks_with(task_name)
    if task_name in UNPAUSABLE_TASKS:
        raise ScheduleNotPausableError
    await crud.put_pause(
        db,
        task_name,
        reason_category=body.reason.category,
        until=body.until,
        actor_id=admin_id,
    )
    await record_audit(
        db,
        AuditEventType.SCHEDULE_PAUSED.event_type,
        actor_type=ActorType.ADMIN,
        actor_user_id=admin_id,
        details={
            "task_name": task_name,
            "until": None if body.until is None else body.until.isoformat(),
        },
        ip_address=ip_address,
        reason=audit_reason(body.reason),
    )
    await db.commit()
    await announce_pauses_changed()
    logger.info("jobs.schedule_paused", user_id=str(admin_id), task_name=task_name)
    return await _schedule_of(db, registry, task_name, crons)


async def resume_schedule(
    db: AsyncSession,
    registry: Registry,
    task_name: str,
    reason: ChangeReason,
    *,
    admin_id: uuid.UUID,
    ip_address: str | None,
) -> ScheduleResponse:
    """End a scheduled task's pause now, in every process.

    Args:
        db: The request's session; committed here.
        registry: The app's registry.
        task_name: A task with a cron schedule.
        reason: Why; recorded with the audit event.
        admin_id: The signed-in admin.
        ip_address: The admin's client address, for the audit event.

    Returns:
        The schedule without a pause.

    Raises:
        ScheduleNotFoundError: No scheduled task has this name.
        ScheduleNotPausedError: It is not paused.
    """
    crons = _cron_tasks_with(task_name)
    if not await crud.delete_active_pause(db, task_name):
        raise ScheduleNotPausedError
    await record_audit(
        db,
        AuditEventType.SCHEDULE_RESUMED.event_type,
        actor_type=ActorType.ADMIN,
        actor_user_id=admin_id,
        details={"task_name": task_name, "expired": False},
        ip_address=ip_address,
        reason=audit_reason(reason),
    )
    await db.commit()
    await announce_pauses_changed()
    logger.info("jobs.schedule_resumed", user_id=str(admin_id), task_name=task_name)
    return await _schedule_of(db, registry, task_name, crons)


async def run_schedule_now(
    db: AsyncSession,
    task_name: str,
    reason: ChangeReason,
    *,
    admin_id: uuid.UUID,
    ip_address: str | None,
) -> DispatchAcceptedResponse:
    """Send one run of a scheduled task now; it runs even while paused.

    Args:
        db: The request's session; committed here.
        task_name: A task with a cron schedule.
        reason: Why; recorded with the audit event.
        admin_id: The signed-in admin.
        ip_address: The admin's client address, for the audit event.

    Returns:
        The dispatch the relay sends after the commit.

    Raises:
        ScheduleNotFoundError: No scheduled task has this name.
    """
    _cron_tasks_with(task_name)
    dispatch_id = await dispatch_task(
        db, DispatchKind.RUN_NOW, task_name, {}, actor_id=admin_id
    )
    await record_audit(
        db,
        AuditEventType.SCHEDULE_RUN_REQUESTED.event_type,
        actor_type=ActorType.ADMIN,
        actor_user_id=admin_id,
        details={"task_name": task_name, "dispatch_id": str(dispatch_id)},
        ip_address=ip_address,
        reason=audit_reason(reason),
    )
    await db.commit()
    logger.info(
        "jobs.schedule_run_requested",
        user_id=str(admin_id),
        task_name=task_name,
        dispatch_id=str(dispatch_id),
    )
    return DispatchAcceptedResponse(dispatch_id=dispatch_id)


async def finish_expired_pauses(db: AsyncSession) -> int:
    """Delete the pauses past their `until` and record each end; for the periodic task.

    The system is the actor. Commits, then announces the change.

    Args:
        db: The task's session.

    Returns:
        The number of pauses ended.
    """
    ended = await end_expired_pauses(db)
    for pause in ended:
        await record_audit(
            db,
            AuditEventType.SCHEDULE_RESUMED.event_type,
            actor_type=ActorType.SYSTEM,
            details={
                "task_name": pause.task_name,
                "expired": True,
                "until": pause.until.isoformat(),
            },
        )
    await db.commit()
    if ended:
        await announce_pauses_changed()
    return len(ended)
