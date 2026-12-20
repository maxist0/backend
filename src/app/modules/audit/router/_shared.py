"""Helpers of the audit admin routes: dependencies, the filters, the errors."""

import uuid
from typing import Annotated

from fastapi import Query
from fastapi.exceptions import RequestValidationError
from pydantic import AwareDatetime, StringConstraints

from app.core import (
    ActorType,
    PermissionDeniedError,
    RateLimitedError,
    Unauthorized,
    rate_limit,
)
from app.modules.audit.schemas import AuditEventFilters, Outcome
from app.modules.audit.service import EVENT_READ
from app.modules.users import (
    PasswordChangeRequiredError,
    by_admin_user,
    require_platform_permission,
)

# Every read: a generous limit per admin (the table pages and the timeline
# fetch often), then the permission.
READ_DEPENDENCIES = [
    rate_limit("audit.read.user", "600/minute", key=by_admin_user),
    require_platform_permission(EVENT_READ),
]
READ_ERRORS = (
    Unauthorized,
    PasswordChangeRequiredError,
    PermissionDeniedError,
    422,
    RateLimitedError,
)

EventType = Annotated[
    str,
    StringConstraints(pattern=r"^[a-z][a-z0-9_]*\.[a-z][a-z0-9_.]*$", max_length=128),
]
ModuleName = Annotated[
    str, StringConstraints(pattern=r"^[a-z][a-z0-9_]*$", max_length=64)
]


def event_filters(  # noqa: PLR0913 - one parameter per query parameter
    *,
    event_types: Annotated[
        list[EventType] | None,
        Query(
            alias="event_type",
            max_length=50,
            description="Repeatable; `<module>.<value>`, any of them.",
        ),
    ] = None,
    modules: Annotated[
        list[ModuleName] | None,
        Query(
            alias="module",
            max_length=20,
            description="Repeatable; the events of any of these modules (`core` "
            "for the core's own).",
        ),
    ] = None,
    actor_types: Annotated[
        list[ActorType] | None,
        Query(
            alias="actor_type",
            max_length=len(ActorType),
            description="Repeatable; any of these actor types.",
        ),
    ] = None,
    outcomes: Annotated[
        list[Outcome] | None,
        Query(
            alias="outcome",
            max_length=len(Outcome),
            description="Repeatable; `success` or `failure`.",
        ),
    ] = None,
    actor: Annotated[
        uuid.UUID | None,
        Query(
            description="A user id: the events this user caused. Needs "
            "`audit:subject.read`."
        ),
    ] = None,
    target: Annotated[
        uuid.UUID | None,
        Query(
            description="A user id: the events about this user. Needs "
            "`audit:subject.read`."
        ),
    ] = None,
    org_id: Annotated[uuid.UUID | None, Query()] = None,
    request_id: Annotated[str | None, Query(min_length=1, max_length=128)] = None,
    sealed: Annotated[
        bool | None,
        Query(
            description="`true`: only events the sealer has chained; `false`: "
            "only those it has not yet."
        ),
    ] = None,
    occurred_from: Annotated[
        AwareDatetime | None,
        Query(description="At or after; RFC 3339 with an offset."),
    ] = None,
    occurred_to: Annotated[
        AwareDatetime | None,
        Query(description="Before; RFC 3339 with an offset."),
    ] = None,
) -> AuditEventFilters:
    """The search's filters from the query; an empty time range is a 422.

    Raises:
        RequestValidationError: `occurred_from` not before `occurred_to`; a
            422 at `query.occurred_to`.
    """
    if (
        occurred_from is not None
        and occurred_to is not None
        and occurred_from >= occurred_to
    ):
        raise RequestValidationError(
            [
                {
                    "type": "value_error",
                    "loc": ("query", "occurred_to"),
                    "msg": "Must be after occurred_from",
                }
            ]
        )
    return AuditEventFilters(
        event_types=tuple(dict.fromkeys(event_types or ())),
        modules=tuple(dict.fromkeys(modules or ())),
        actor_types=tuple(dict.fromkeys(actor_types or ())),
        outcomes=tuple(dict.fromkeys(outcomes or ())),
        actor=actor,
        target=target,
        org_id=org_id,
        request_id=request_id,
        sealed=sealed,
        occurred_from=occurred_from,
        occurred_to=occurred_to,
    )
