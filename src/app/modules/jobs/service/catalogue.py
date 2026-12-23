"""The task catalogue: declared tasks, their labels, figures and next cron runs.

The tasks are the ones this process imported (taskiq's shared broker): the
API imports the same module tasks as the worker, plus the core's own.
"""

import functools
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any

import pycron
from sqlalchemy.ext.asyncio import AsyncSession
from taskiq import async_shared_broker

from app.core import (
    MAX_AGE_LABEL,
    TIMEOUT_LABEL,
    AdminJob,
    Registry,
    module_enabled,
    utcnow,
)
from app.modules.jobs import crud
from app.modules.jobs.errors import AdminJobNotFoundError
from app.modules.jobs.schemas import (
    AdminJobResponse,
    TaskLabelsResponse,
    TaskResponse,
    TaskStatsResponse,
)
from app.modules.jobs.service._shared import CORE_MODULE, cron_of, task_module

NEXT_RUNS_COUNT = 3
# taskiq's scheduler matches each cron expression once a minute; a search
# minute by minute up to 8 days finds the next runs of every weekly schedule.
NEXT_RUNS_HORIZON_MINUTES = 8 * 24 * 60


def declared_tasks() -> dict[str, Mapping[str, Any]]:
    """Every task this process imported, by name, with its labels."""
    return {
        name: declared.labels
        for name, declared in async_shared_broker.get_all_tasks().items()
    }


# Pure and bounded: keyed by the expression and the minute the search starts,
# so the pages polling the schedules search once per minute and expression.
@functools.lru_cache(maxsize=256)
def _matching_minutes(cron: str, start: datetime, count: int) -> tuple[datetime, ...]:
    found: list[datetime] = []
    for offset in range(NEXT_RUNS_HORIZON_MINUTES):
        candidate = start + timedelta(minutes=offset)
        if pycron.is_now(cron, candidate):
            found.append(candidate)
            if len(found) == count:
                break
    return tuple(found)


def next_runs(cron: str, now: datetime, count: int = NEXT_RUNS_COUNT) -> list[datetime]:
    """The next `count` minutes after `now` that the cron expression matches.

    The scheduler sends a run at the start of a matching minute, in UTC, so
    the current minute is past. Fewer than `count` when the expression
    matches less often within 8 days; none for an expression pycron rejects.

    Args:
        cron: A five-field cron expression.
        now: An aware datetime.
        count: How many to find.

    Returns:
        The times in UTC, earliest first.
    """
    start = now.replace(second=0, microsecond=0) + timedelta(minutes=1)
    try:
        return list(_matching_minutes(cron, start, count))
    except ValueError:
        return []


def _seconds(labels: Mapping[str, Any], name: str) -> float | None:
    value = labels.get(name)
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(str(value))
    except ValueError:
        return None


def task_labels(labels: Mapping[str, Any]) -> TaskLabelsResponse:
    """The labels of a task that change how it runs."""
    retry = labels.get("retry_on_error")
    return TaskLabelsResponse(
        retry=retry is True or str(retry).lower() == "true",
        timeout=_seconds(labels, TIMEOUT_LABEL),
        max_age=_seconds(labels, MAX_AGE_LABEL),
        cron=cron_of(labels),
    )


def task_stats_response(row: crud.TaskStatsRow | None) -> TaskStatsResponse:
    """One task's figures; zeros for a task without runs in the period."""
    if row is None:
        return TaskStatsResponse(
            runs=0,
            failure_rate=0.0,
            p50_ms=None,
            p95_ms=None,
            last_success_at=None,
            last_failure_at=None,
        )
    finished = row.succeeded + row.failed
    return TaskStatsResponse(
        runs=row.runs,
        failure_rate=row.failed / finished if finished else 0.0,
        p50_ms=None if row.p50_ms is None else round(row.p50_ms),
        p95_ms=None if row.p95_ms is None else round(row.p95_ms),
        last_success_at=row.last_success_at,
        last_failure_at=row.last_failure_at,
    )


async def list_tasks(db: AsyncSession, registry: Registry) -> list[TaskResponse]:
    """Every declared task with its labels, topics, kill switch and figures.

    Args:
        db: The request's session.
        registry: The app's registry.

    Returns:
        The tasks, sorted by name.
    """
    now = utcnow()
    day = await crud.task_stats(db, now - timedelta(days=1))
    week = await crud.task_stats(db, now - timedelta(days=7))
    topics: dict[str, list[str]] = {}
    for topic, subscriptions in registry.subscriptions.items():
        for subscription in subscriptions:
            topics.setdefault(subscription.task.task_name, []).append(topic)
    result: list[TaskResponse] = []
    for name, labels in sorted(declared_tasks().items()):
        module = task_module(registry, name)
        result.append(
            TaskResponse(
                task_name=name,
                module=module,
                labels=task_labels(labels),
                topics=sorted(topics.get(name, [])),
                kill_switch_on=module == CORE_MODULE or module_enabled(module),
                stats_24h=task_stats_response(day.get(name)),
                stats_7d=task_stats_response(week.get(name)),
            )
        )
    return result


def admin_jobs(registry: Registry) -> list[tuple[str, AdminJob]]:
    """Every manual job the modules declare, with the declaring module."""
    return [
        (module.name, job)
        for module in registry.modules
        if module.admin is not None
        for job in module.admin.jobs
    ]


def find_admin_job(registry: Registry, name: str) -> AdminJob:
    """The manual job whose task has this name.

    Raises:
        AdminJobNotFoundError: No module declares it.
    """
    for _, job in admin_jobs(registry):
        if job.task.task_name == name:
            return job
    raise AdminJobNotFoundError


def list_admin_jobs(registry: Registry) -> list[AdminJobResponse]:
    """Every manual job, in `MODULES` order, with the JSON Schema of its parameters."""
    return [
        AdminJobResponse(
            name=job.task.task_name,
            module=module,
            label_key=job.label_key,
            permission=job.permission,
            params_schema=job.params.model_json_schema(),
        )
        for module, job in admin_jobs(registry)
    ]
