"""Admin route `GET /chain/days`: the status of each day of the chain."""

from datetime import date, timedelta
from typing import Annotated

from fastapi import APIRouter, Query, status
from fastapi.exceptions import RequestValidationError

from app.core import DbSession, problem_responses, utcnow
from app.modules.audit import service
from app.modules.audit.router._shared import READ_DEPENDENCIES, READ_ERRORS
from app.modules.audit.schemas import MAX_RANGE_DAYS, ChainDaysResponse

router = APIRouter()

# Without `from`: a year back from `to`.
DEFAULT_DAYS = 365


@router.get(
    "/chain/days",
    status_code=status.HTTP_200_OK,
    summary="List the days of the audit chain",
    dependencies=READ_DEPENDENCIES,
    responses=problem_responses(*READ_ERRORS),
)
async def list_audit_chain_days(
    db: DbSession,
    first: Annotated[
        date | None, Query(alias="from", description="The first day (UTC).")
    ] = None,
    last: Annotated[
        date | None, Query(alias="to", description="The last day; default today.")
    ] = None,
) -> ChainDaysResponse:
    """List each day from `from` to `to` (default the last 365 days), oldest first.

    `status`: `open` for today's chain; for a past day what the newest
    verification covering it found (`ok` or `broken` with its `problems`),
    or `unchecked`. `last_seq` and `closed_at` come from the day's
    checkpoint. Days after today are left out; at most 366 days (422).
    Needs `audit:event.read`.
    """
    last = last or utcnow().date()
    first = first or last - timedelta(days=DEFAULT_DAYS - 1)
    if first > last:
        raise RequestValidationError(
            [
                {
                    "type": "value_error",
                    "loc": ("query", "to"),
                    "msg": "Must not be before from",
                }
            ]
        )
    if (last - first).days + 1 > MAX_RANGE_DAYS:
        raise RequestValidationError(
            [
                {
                    "type": "value_error",
                    "loc": ("query", "to"),
                    "msg": f"The range covers at most {MAX_RANGE_DAYS} days",
                }
            ]
        )
    return await service.chain_days(db, first, last)
