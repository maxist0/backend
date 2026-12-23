"""Error codes of the jobs module."""

from app.core import Conflict, NotFound


class JobRunNotFoundError(NotFound):
    """No run record has this id (or the cleanup deleted it)."""

    code = "job_run_not_found"
    detail = "No run record has this id"


class JobMessageNotFoundError(NotFound):
    """No run record and no dead letter carries this task id."""

    code = "job_message_not_found"
    detail = "No run and no dead letter has this task id"


class DispatchNotFoundError(NotFound):
    """No dispatch has this id (or the cleanup deleted it)."""

    code = "dispatch_not_found"
    detail = "No dispatch has this id"


class DeadLetterNotFoundError(NotFound):
    """No dead letter has this id (or the cleanup deleted it)."""

    code = "dead_letter_not_found"
    detail = "No dead letter has this id"


class DeadLetterNotOpenError(Conflict):
    """The dead letter was already replayed or discarded."""

    code = "dead_letter_not_open"
    detail = "The dead letter was already replayed or discarded"


class DeadLetterTaskUnknownError(Conflict):
    """The dead letter's task is no longer declared, so it cannot be sent."""

    code = "dead_letter_task_unknown"
    detail = "The dead letter's task no longer exists"


class TaskNotFoundError(NotFound):
    """No task of this name is declared in this deployment."""

    code = "task_not_found"
    detail = "No task has this name"


class ScheduleNotFoundError(NotFound):
    """No task of this name runs on a cron schedule."""

    code = "schedule_not_found"
    detail = "No scheduled task has this name"


class ScheduleNotPausedError(Conflict):
    """The scheduled task is not paused, so there is nothing to resume."""

    code = "schedule_not_paused"
    detail = "The scheduled task is not paused"


class ScheduleNotPausableError(Conflict):
    """The task ends expired pauses; pausing it would leave their ends unrecorded."""

    code = "schedule_not_pausable"
    detail = "This scheduled task cannot be paused"


class AdminJobNotFoundError(NotFound):
    """No module declares a manual job of this name."""

    code = "admin_job_not_found"
    detail = "No module declares a manual job of this name"
