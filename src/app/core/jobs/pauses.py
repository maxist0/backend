"""The process's snapshot of paused tasks, loaded through the control loop.

The worker's tracking middleware asks `is_paused` before each run; it never
reads the database for it. The `jobs` module writes `job_pauses` and calls
`announce_pauses_changed()` after its commit. See ADR 0035.
"""

import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from types import MappingProxyType

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.audit.models import ReasonCategory
from app.core.database import utcnow
from app.core.errors import log_unexpected_error
from app.core.jobs.models import JobPause
from app.core.logging import get_logger

logger = get_logger(__name__)

# The control channel kind (`app.core.control`) of a pause change.
PAUSES_CHANGED = "jobs_pauses"

type Notify = Callable[[], Awaitable[None]]


@dataclass(slots=True)
class _Pauses:
    # Task name to the end of its pause; None pauses until resumed.
    until: Mapping[str, datetime | None] = field(
        default_factory=dict[str, datetime | None]
    )
    notify: Notify | None = None


_pauses = _Pauses()


@dataclass(frozen=True, slots=True)
class EndedPause:
    """A pause `end_expired_pauses` removed, for the `jobs` module's audit event."""

    task_name: str
    reason_category: ReasonCategory
    until: datetime
    actor_id: uuid.UUID | None


def install_pauses(*, notify: Notify | None) -> None:
    """Set how a change reaches every process; called by `start_control`."""
    _pauses.notify = notify


async def announce_pauses_changed() -> None:
    """Tell every process to reload the pauses; call it after the commit."""
    if _pauses.notify is not None:
        await _pauses.notify()


async def reload_pauses(session_factory: async_sessionmaker[AsyncSession]) -> None:
    """Load every pause from the database and make it the process's snapshot."""
    async with session_factory() as db:
        rows = (await db.execute(select(JobPause.task_name, JobPause.until))).all()
    _pauses.until = MappingProxyType(dict(rows))


async def refresh_pauses(session_factory: async_sessionmaker[AsyncSession]) -> None:
    """`reload_pauses` for the control loop: a failure keeps the old snapshot."""
    try:
        await reload_pauses(session_factory)
    except Exception as exc:  # noqa: BLE001 - the process keeps the last snapshot
        log_unexpected_error(logger, "jobs.pauses_reload_failed", exc)


def set_pauses(until: Mapping[str, datetime | None]) -> None:
    """Replace the snapshot without a database; for tests."""
    _pauses.until = MappingProxyType(dict(until))


def is_paused(task_name: str, now: datetime | None = None) -> bool:
    """Whether `task_name` is paused now; a pause past its `until` no longer counts."""
    if task_name not in _pauses.until:
        return False
    until = _pauses.until[task_name]
    return until is None or until > (now or utcnow())


async def end_expired_pauses(db: AsyncSession) -> list[EndedPause]:
    """Delete the pauses whose `until` has passed, in the caller's transaction.

    The caller (the `jobs` module's periodic task) records an audit event
    for each, commits, then calls `announce_pauses_changed()`. Until then
    the expired pauses already do not count (`is_paused`).

    Returns:
        The deleted pauses.
    """
    rows = await db.execute(
        delete(JobPause)
        .where(JobPause.until <= func.now())
        .returning(
            JobPause.task_name,
            JobPause.reason_category,
            JobPause.until,
            JobPause.actor_id,
        )
        .execution_options(synchronize_session=False)
    )
    return [
        EndedPause(
            task_name=name, reason_category=category, until=until, actor_id=actor
        )
        for name, category, until, actor in rows.all()
        if until is not None
    ]
