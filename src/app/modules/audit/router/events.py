"""Admin route `GET /events`: the search of the audit trail."""

from typing import Annotated

from fastapi import APIRouter, Depends, Query, status

from app.core import (
    DbSession,
    RegistryDep,
    SortedPageParams,
    problem_responses,
    sorted_pagination,
)
from app.modules.audit import service
from app.modules.audit.router._shared import (
    READ_DEPENDENCIES,
    READ_ERRORS,
    event_filters,
)
from app.modules.audit.schemas import AuditEventFilters, AuditEventPage, EventSort
from app.modules.users import AdminUser

router = APIRouter()

# The sorted pagination of the core with one sort key; `_events_page` passes
# `sort` always, so a cursor carries the order it was made for.
_sorted_page = sorted_pagination("occurred_at", max_keys=1, max_page_size=200)
# A cursor of this list holds one timestamp: about 120 characters.
_CURSOR_MAX_LENGTH = 512


def _events_page(
    limit: Annotated[
        int, Query(ge=1, le=200, description="Items per page, 1 to 200.")
    ] = 50,
    cursor: Annotated[
        str | None,
        Query(
            max_length=_CURSOR_MAX_LENGTH,
            description="`next_cursor` of the previous page; omit it for the first.",
        ),
    ] = None,
    sort: Annotated[
        EventSort, Query(description="Newest first (default) or oldest first.")
    ] = EventSort.NEWEST_FIRST,
) -> SortedPageParams:
    return _sorted_page(limit=limit, cursor=cursor, sort=sort.value)


@router.get(
    "/events",
    status_code=status.HTTP_200_OK,
    summary="Search the audit trail",
    dependencies=READ_DEPENDENCIES,
    responses=problem_responses(*READ_ERRORS),
)
async def list_audit_events(
    *,
    db: DbSession,
    registry: RegistryDep,
    admin: AdminUser,
    page: Annotated[SortedPageParams, Depends(_events_page)],
    filters: Annotated[AuditEventFilters, Depends(event_filters)],
) -> AuditEventPage:
    """List audit events, newest first unless `sort=occurred_at:asc`.

    Every filter given narrows the list; the values of a repeatable one
    widen it among themselves. `outcome=failure` selects the types modules
    mark as failures and verifications that found a problem. `actor` and
    `target` take a user id and need `audit:subject.read` (403
    `permission_denied`). `occurred_from` is inclusive, `occurred_to`
    exclusive; an empty range is a 422. `total` counts up to 10,000;
    `total_capped` says there are more. Each item lists its references
    (`refs`): user ids only with `audit:subject.read`, labels only with the
    permission of the entity's kind. Needs `audit:event.read`.
    """
    return await service.list_events(db, registry, admin.id, filters, page)
