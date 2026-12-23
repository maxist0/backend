"""Background job tracking: run records, dead letters, dispatch, pauses, presence.

Importing the package registers the four tables and the cleanup task. The
tracking middleware and the worker presence run only in the worker
(`app.worker`). Design: ADR 0035.
"""

from app.core.jobs.cleanup import delete_old_job_records, jobs_cleanup_task
from app.core.jobs.dispatch import dispatch_batch, dispatch_task, relay_dispatches
from app.core.jobs.models import (
    DeadLetter,
    DeadLetterReason,
    DeadLetterStatus,
    DispatchKind,
    JobDispatch,
    JobPause,
    JobRun,
    JobRunStatus,
)
from app.core.jobs.pauses import (
    PAUSES_CHANGED,
    EndedPause,
    announce_pauses_changed,
    end_expired_pauses,
    install_pauses,
    is_paused,
    refresh_pauses,
    reload_pauses,
    set_pauses,
)
from app.core.jobs.presence import (
    QueueState,
    RunningTask,
    SchedulerInstance,
    StateRedis,
    WorkerPresence,
    WorkerState,
    get_state_redis,
    open_state_redis,
    read_queue_state,
    run_presence_loop,
    stop_presence,
)
from app.core.jobs.tracking import (
    DEAD_LETTER_LABELS,
    REPLAY_LABELS,
    JobTrackingMiddleware,
    dead_letter_labels,
    decide_skip,
    run_outcome,
    task_summary,
)

__all__ = [
    "DEAD_LETTER_LABELS",
    "PAUSES_CHANGED",
    "REPLAY_LABELS",
    "DeadLetter",
    "DeadLetterReason",
    "DeadLetterStatus",
    "DispatchKind",
    "EndedPause",
    "JobDispatch",
    "JobPause",
    "JobRun",
    "JobRunStatus",
    "JobTrackingMiddleware",
    "QueueState",
    "RunningTask",
    "SchedulerInstance",
    "StateRedis",
    "WorkerPresence",
    "WorkerState",
    "announce_pauses_changed",
    "dead_letter_labels",
    "decide_skip",
    "delete_old_job_records",
    "dispatch_batch",
    "dispatch_task",
    "end_expired_pauses",
    "get_state_redis",
    "install_pauses",
    "is_paused",
    "jobs_cleanup_task",
    "open_state_redis",
    "read_queue_state",
    "refresh_pauses",
    "relay_dispatches",
    "reload_pauses",
    "run_outcome",
    "run_presence_loop",
    "set_pauses",
    "stop_presence",
    "task_summary",
]
