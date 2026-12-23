"""HTTP routes of the jobs module.

`router` is the public router (empty). `admin_router` is its admin API, which
`create_app()` mounts under `<API_PREFIX>/admin/jobs` behind `admin_access`
(ADR 0021). One file per route (ADR 0032).
"""

from fastapi import APIRouter

from app.modules.jobs.router import (
    admin_job_runs,
    admin_jobs,
    dead_letter,
    dead_letter_discard,
    dead_letter_replay,
    dead_letters,
    dead_letters_badge,
    dead_letters_replay,
    dispatch,
    message,
    overview,
    run,
    runs,
    schedule_pause,
    schedule_resume,
    schedule_run,
    schedules,
    task_catalogue,
)

router = APIRouter(prefix="/jobs", tags=["jobs"])

admin_router = APIRouter(tags=["admin: jobs"])
admin_router.include_router(overview.router)
admin_router.include_router(runs.router)
admin_router.include_router(run.router)
admin_router.include_router(message.router)
admin_router.include_router(dispatch.router)
admin_router.include_router(dead_letters.router)
# Before `/dead-letters/{dead_letter_id}`, which would otherwise take
# `badge` as an id and answer 422.
admin_router.include_router(dead_letters_badge.router)
admin_router.include_router(dead_letters_replay.router)
admin_router.include_router(dead_letter.router)
admin_router.include_router(dead_letter_replay.router)
admin_router.include_router(dead_letter_discard.router)
admin_router.include_router(schedules.router)
admin_router.include_router(schedule_pause.router)
admin_router.include_router(schedule_resume.router)
admin_router.include_router(schedule_run.router)
admin_router.include_router(task_catalogue.router)
admin_router.include_router(admin_jobs.router)
admin_router.include_router(admin_job_runs.router)

__all__ = ["admin_router", "router"]
