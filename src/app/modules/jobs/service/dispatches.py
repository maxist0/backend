"""Dispatches: one admin replay or start with the runs it caused, and labels."""

import uuid
from collections.abc import Mapping, Sequence

from sqlalchemy.ext.asyncio import AsyncSession

from app.core import EntityLabel, installed_registry
from app.modules.jobs import crud
from app.modules.jobs.errors import DispatchNotFoundError
from app.modules.jobs.schemas import DispatchResponse
from app.modules.jobs.service._shared import run_response, task_module
from app.modules.jobs.service.catalogue import declared_tasks

# The description of a dispatch whose message has not run yet.
PENDING = "pending"


def _uuids(ids: Sequence[str]) -> list[uuid.UUID]:
    parsed: list[uuid.UUID] = []
    for value in ids:
        try:
            parsed.append(uuid.UUID(value))
        except ValueError:
            continue
    return parsed


async def get_dispatch(db: AsyncSession, dispatch_id: uuid.UUID) -> DispatchResponse:
    """One dispatch with the runs of the message it sent; never its arguments.

    Raises:
        DispatchNotFoundError: No dispatch has this id.
    """
    row = await crud.get_dispatch(db, dispatch_id)
    if row is None:
        raise DispatchNotFoundError
    runs = await crud.runs_of_dispatch(db, dispatch_id)
    return DispatchResponse(
        id=row.id,
        kind=row.kind,
        task_name=row.task_name,
        dead_letter_id=row.dead_letter_id,
        created_at=row.created_at,
        dispatched_at=row.dispatched_at,
        runs=[run_response(run) for run in runs],
    )


async def dispatch_labels(
    db: AsyncSession, ids: Sequence[str]
) -> Mapping[str, EntityLabel]:
    """`<kind> <task name>` of each existing dispatch, with its latest run's status.

    Args:
        db: The request's session.
        ids: Dispatch ids as strings; one that is not a UUID names nothing.

    Returns:
        The label of each dispatch found, by its id in canonical form; the
        description is `pending` while its message has not run.
    """
    found = await crud.dispatch_labels(db, _uuids(ids))
    return {
        str(key): EntityLabel(
            f"{kind.value} {task_name}",
            description=PENDING if status is None else status.value,
        )
        for key, (kind, task_name, status) in found.items()
    }


async def task_entity_labels(
    _db: AsyncSession, ids: Sequence[str]
) -> Mapping[str, EntityLabel]:
    """The task name and declaring module of each task in `ids` this process knows.

    Args:
        _db: Unused; the tasks come from taskiq's shared broker.
        ids: Task names.

    Returns:
        The label of each known task, by its name.
    """
    known = declared_tasks()
    registry = installed_registry()
    return {
        name: EntityLabel(name, description=task_module(registry, name))
        for name in ids
        if name in known
    }
