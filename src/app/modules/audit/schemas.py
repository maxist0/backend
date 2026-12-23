"""Request and response models of the audit admin API.

The search and its rights: documentation/audit.md#the-admin-api.
"""

import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from enum import StrEnum
from typing import Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    ValidationInfo,
    field_validator,
)

from app.core import ActorType, utcnow

# The longest range one verification or one day list covers.
MAX_RANGE_DAYS = 366


class Outcome(StrEnum):
    """Whether an event records something that worked or a failure."""

    SUCCESS = "success"
    FAILURE = "failure"


class RefRole(StrEnum):
    """Where in an event a reference comes from."""

    ACTOR = "actor"
    TARGET = "target"
    ORG = "org"
    DETAIL = "detail"


class Bucket(StrEnum):
    """The width of a histogram bucket."""

    MINUTE = "1m"
    FIVE_MINUTES = "5m"
    FIFTEEN_MINUTES = "15m"
    HOUR = "1h"
    SIX_HOURS = "6h"
    DAY = "1d"

    @property
    def width(self) -> timedelta:
        """The bucket's width."""
        return _BUCKET_WIDTHS[self]


_BUCKET_WIDTHS = {
    Bucket.MINUTE: timedelta(minutes=1),
    Bucket.FIVE_MINUTES: timedelta(minutes=5),
    Bucket.FIFTEEN_MINUTES: timedelta(minutes=15),
    Bucket.HOUR: timedelta(hours=1),
    Bucket.SIX_HOURS: timedelta(hours=6),
    Bucket.DAY: timedelta(days=1),
}


class EventSort(StrEnum):
    """The orders of the event list."""

    NEWEST_FIRST = "occurred_at:desc"
    OLDEST_FIRST = "occurred_at:asc"


@dataclass(frozen=True, slots=True)
class AuditEventFilters:
    """The filters of the event list and the histogram; each narrows the result.

    Values of one tuple widen it among themselves (OR).
    """

    event_types: tuple[str, ...] = ()
    modules: tuple[str, ...] = ()
    actor_types: tuple[ActorType, ...] = ()
    outcomes: tuple[Outcome, ...] = ()
    actor: uuid.UUID | None = None
    target: uuid.UUID | None = None
    org_id: uuid.UUID | None = None
    request_id: str | None = None
    # True: only sealed events; False: only those the sealer has not chained.
    sealed: bool | None = None
    occurred_from: datetime | None = None
    occurred_to: datetime | None = None


class AuditRefItem(BaseModel):
    """An entity an event names: its actor, its target, its organization or a detail."""

    role: RefRole
    key: str | None = Field(
        description="The `details` key for `role` `detail`; null otherwise."
    )
    kind: str | None = Field(
        description="The entity kind, for example `users.user`; null if no module "
        "declares one for this place."
    )
    id: str | None = Field(
        description="The entity's id. For a user (actor, target) only with "
        "`audit:subject.read`; null when the user was forgotten."
    )
    pseudonym: str | None = Field(
        description="The audit pseudonym of an actor or target user."
    )
    label: str | None = Field(
        description="A name for the entity, when the admin holds the kind's read "
        "permission and the entity still exists."
    )
    description: str | None = Field(
        default=None,
        description="A second line under `label` that tells entities of the same "
        "name apart (a user's email); null when the kind has none or `label` is null.",
    )
    gone: bool = Field(
        default=False,
        description="True when the admin may read the kind but the entity no longer "
        "exists (deleted, or removed by a retention cleanup such as job runs).",
    )


class AuditEventItem(BaseModel):
    """One audit event as the admin search shows it."""

    id: uuid.UUID
    occurred_at: datetime
    event_type: str = Field(
        description="`<module>.<value>`, for example `users.login_failed`."
    )
    module: str = Field(description="The part of `event_type` before the dot.")
    outcome: Outcome
    actor_type: ActorType
    org_id: uuid.UUID | None
    request_id: str | None
    sealed: bool = Field(description="The sealer has chained the event.")
    details: dict[str, JsonValue] = Field(
        description="Flat values without personal data: ids, counts, reasons."
    )
    refs: list[AuditRefItem]


class AuditEventPage(BaseModel):
    """One page of the event list."""

    items: list[AuditEventItem]
    next_cursor: str | None = Field(
        description="Opaque; pass it as `cursor` with the same `sort` for the next "
        "page. `null` on the last page."
    )
    total: int = Field(description="Matching events, counted up to 10,000.")
    total_capped: bool = Field(description="More than 10,000 events match.")


class AuditEventDetail(AuditEventItem):
    """One audit event with its place in the chain."""

    chain: date | None = Field(
        description="The UTC day of the chain; null until sealed."
    )
    seq: int | None
    prev_hash: str | None
    row_hash: str | None
    sealed_at: datetime | None
    integrity: Literal["unsealed", "ok", "mismatch"] = Field(
        description="Whether the row's hash, computed again, matches `row_hash`."
    )
    has_client_data: bool = Field(
        description="An IP address, user agent or reason text is stored "
        "(deleted after 90 days)."
    )


class ClientDataResponse(BaseModel):
    """The client address, user agent and reason text of an event."""

    ip_address: str | None
    user_agent: str | None
    reason: str | None = Field(
        description="The free text of the reason an admin gave for the change; "
        "its category is `details.reason_category`."
    )


class HistogramBucket(BaseModel):
    """The events of one time bucket."""

    start: datetime
    count: int
    failures: int
    by_module: dict[str, int]


class HistogramResponse(BaseModel):
    """Event counts over time; buckets without events are left out."""

    bucket: Bucket
    buckets: list[HistogramBucket]


class EventTypeItem(BaseModel):
    """One registered event type."""

    event_type: str
    value: str
    failure: bool = Field(description="The type records a failure.")


class EventTypeModule(BaseModel):
    """The event types of one module (or the core)."""

    module: str
    types: list[EventTypeItem]


class EventTypesResponse(BaseModel):
    """Every registered event type, by module."""

    modules: list[EventTypeModule]


class OpenChain(BaseModel):
    """Today's chain, which the sealer still extends."""

    chain: date | None = Field(
        description="The open chain's day; null if nothing was sealed into it."
    )
    last_seq: int
    unsealed: int = Field(description="Events the sealer has not chained yet.")
    oldest_unsealed_age_seconds: float | None


class LastVerification(BaseModel):
    """The newest `core.chain_verified` event."""

    event_id: uuid.UUID
    occurred_at: datetime
    actor_type: ActorType
    first: date
    last: date
    problems: int
    first_problem: str | None


class ChainStatusResponse(BaseModel):
    """The state of the hash chain."""

    open: OpenChain
    last_verification: LastVerification | None
    retention_days: int


class ChainDay(BaseModel):
    """One day of the chain and what the latest verification of it found."""

    day: date
    last_seq: int | None = Field(
        description="From the checkpoint; null until the day is closed."
    )
    closed_at: datetime | None
    status: Literal["ok", "broken", "unchecked", "open"]
    problems: int


class ChainDaysResponse(BaseModel):
    """The days of a range, oldest first."""

    days: list[ChainDay]


class CreateVerificationRequest(BaseModel):
    """The days to verify, both inclusive, at most 366."""

    model_config = ConfigDict(extra="forbid", populate_by_name=False)

    first: date = Field(alias="from")
    last: date = Field(alias="to")

    @field_validator("last")
    @classmethod
    def _range(cls, last: date, info: ValidationInfo) -> date:
        first = info.data.get("first")
        if last > utcnow().date():
            raise ValueError("must not be in the future")
        if isinstance(first, date):
            if last < first:
                raise ValueError("must not be before `from`")
            if (last - first).days + 1 > MAX_RANGE_DAYS:
                raise ValueError(f"the range covers at most {MAX_RANGE_DAYS} days")
        return last


class VerificationProblem(BaseModel):
    """A place where a chain does not verify."""

    chain: date
    seq: int | None
    problem: str = Field(
        description="`hash_mismatch`, `prev_hash_mismatch`, `missing_rows`, "
        "`checkpoint_mismatch` or `checkpoint_missing`."
    )


class VerificationResponse(BaseModel):
    """The result of a verification; it is recorded as `core.chain_verified`."""

    event_id: uuid.UUID
    first: date
    last: date
    ok: bool
    problems: list[VerificationProblem] = Field(
        description="The first 1,000 problems in chain order."
    )
