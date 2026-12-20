"""Admin route `GET /events/histogram`: event counts over time."""

from typing import Annotated

from fastapi import APIRouter, Depends, Query, status
from fastapi.exceptions import RequestValidationError

from app.core import DbSession, RegistryDep, problem_responses
from app.modules.audit import service
from app.modules.audit.router._shared import (
    READ_DEPENDENCIES,
    READ_ERRORS,
    event_filters,
)
from app.modules.audit.schemas import AuditEventFilters, Bucket, HistogramResponse
from app.modules.users import AdminUser

router = APIRouter()

# Buckets one answer may span: a year of days, a day of 5-minute buckets.
MAX_BUCKETS = 500


def _invalid(field: str, message: str) -> RequestValidationError:
    return RequestValidationError(
        [{"type": "value_error", "loc": ("query", field), "msg": message}]
    )


@router.get(
    "/events/histogram",
    status_code=status.HTTP_200_OK,
    summary="Count audit events over time",
    dependencies=READ_DEPENDENCIES,
    responses=problem_responses(*READ_ERRORS),
)
async def audit_event_histogram(
    *,
    db: DbSession,
    registry: RegistryDep,
    admin: AdminUser,
    filters: Annotated[AuditEventFilters, Depends(event_filters)],
    bucket: Annotated[Bucket, Query(description="The width of a bucket.")],
) -> HistogramResponse:
    """Count the events of the search's filters per time bucket.

    `occurred_from` and `occurred_to` are required. Buckets start at whole
    minutes, hours and UTC days; at most 500 per answer (422 at `bucket`).
    Buckets without events are left out. Each has its `count`, its
    `failures` and the count per module. Needs `audit:event.read`.
    """
    if filters.occurred_from is None:
        raise _invalid("occurred_from", "Field required")
    if filters.occurred_to is None:
        raise _invalid("occurred_to", "Field required")
    if (
        service.bucket_count(filters.occurred_from, filters.occurred_to, bucket.width)
        > MAX_BUCKETS
    ):
        raise _invalid("bucket", f"The range spans more than {MAX_BUCKETS} buckets")
    return await service.histogram(db, registry, admin.id, filters, bucket)
