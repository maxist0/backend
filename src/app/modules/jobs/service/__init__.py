"""Use cases of the jobs admin API: runs, dead letters, schedules, manual starts.

The tracking, the dispatch and the pauses are core (`app.core.jobs`): the
worker records every run and dead letter there, the relay sends the
dispatches. This package reads them for the admin pages and makes every
change with the admin, the reason and an audit event. One file per use
case, re-exported here. See ADR 0035.
"""

from app.modules.jobs.service._shared import MANAGE, READ, AuditEventType
from app.modules.jobs.service.catalogue import (
    find_admin_job,
    list_admin_jobs,
    list_tasks,
    next_runs,
)
from app.modules.jobs.service.dead_letters import (
    badge_tone,
    dead_letter_badge,
    dead_letter_labels,
    discard_dead_letter,
    get_dead_letter,
    list_dead_letters,
    replay_dead_letter,
    replay_dead_letters_of_task,
)
from app.modules.jobs.service.dispatches import (
    dispatch_labels,
    get_dispatch,
    task_entity_labels,
)
from app.modules.jobs.service.manual import start_admin_job
from app.modules.jobs.service.overview import jobs_overview
from app.modules.jobs.service.runs import get_message, get_run, list_runs
from app.modules.jobs.service.schedules import (
    finish_expired_pauses,
    list_schedules,
    pause_schedule,
    resume_schedule,
    run_schedule_now,
)

__all__ = [
    "MANAGE",
    "READ",
    "AuditEventType",
    "badge_tone",
    "dead_letter_badge",
    "dead_letter_labels",
    "discard_dead_letter",
    "dispatch_labels",
    "find_admin_job",
    "finish_expired_pauses",
    "get_dead_letter",
    "get_dispatch",
    "get_message",
    "get_run",
    "jobs_overview",
    "list_admin_jobs",
    "list_dead_letters",
    "list_runs",
    "list_schedules",
    "list_tasks",
    "next_runs",
    "pause_schedule",
    "replay_dead_letter",
    "replay_dead_letters_of_task",
    "resume_schedule",
    "run_schedule_now",
    "start_admin_job",
    "task_entity_labels",
]
