"""Use cases of the audit admin API: the search, one event, the chain status.

The trail and its chain are core (`app.core.audit`); this module reads
them. References to other modules' objects are labelled through the
registry's entity kinds, so the module imports no other module (ADR 0034).
See documentation/audit.md#the-admin-api.
"""

import uuid
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from typing import Literal

from sqlalchemy.ext.asyncio import AsyncSession

from app.core import (
    USER_TARGET,
    ActorType,
    AuditEvent,
    EntityKind,
    EntityLabel,
    PermissionDeniedError,
    Registry,
    SortedPageParams,
    count_denied,
    database_now,
    find_audit_pseudonym,
    get_logger,
    platform_permissions,
    record_audit,
    record_chain_verified,
    verify_chains,
)
from app.modules.audit import crud
from app.modules.audit.errors import AuditEventNotFoundError, ClientDataNotFoundError
from app.modules.audit.schemas import (
    AuditEventDetail,
    AuditEventFilters,
    AuditEventItem,
    AuditEventPage,
    AuditRefItem,
    Bucket,
    ChainDay,
    ChainDaysResponse,
    ChainStatusResponse,
    ClientDataResponse,
    CreateVerificationRequest,
    EventTypeItem,
    EventTypeModule,
    EventTypesResponse,
    HistogramBucket,
    HistogramResponse,
    LastVerification,
    OpenChain,
    Outcome,
    RefRole,
    VerificationProblem,
    VerificationResponse,
)

logger = get_logger(__name__)

# The platform permissions of the audit admin API (`Module.permissions`).
EVENT_READ = "audit:event.read"
SUBJECT_READ = "audit:subject.read"
PII_READ = "audit:pii.read"
CHAIN_VERIFY = "audit:chain.verify"

# A verification answers with this many problems at most; the event records
# the full count.
PROBLEMS_SHOWN = 1000
# The day list reads at most this many verification events: one per day from
# the sealer for a year, plus the admins' checks.
VERIFICATIONS_READ = 2000
CORE_MODULE = "core"


class AuditEventType(StrEnum):
    """The audit event types of the module, stored as `audit.<value>`."""

    # An admin read the IP address and user agent of an event.
    CLIENT_DATA_READ = "client_data_read"

    @property
    def event_type(self) -> str:
        """The stored type, `audit.<value>`."""
        return f"audit.{self.value}"


def _module_of(event_type: str) -> str:
    return event_type.partition(".")[0]


def _is_failure(event: AuditEvent, failure_types: Collection[str]) -> bool:
    """The same rule as `crud.failure_condition`, for one loaded event."""
    if event.event_type in failure_types:
        return True
    if event.event_type != crud.CHAIN_VERIFIED:
        return False
    problems = event.details.get("problems")
    return not (type(problems) is int and problems == 0)


async def _held(
    db: AsyncSession, registry: Registry, admin_id: uuid.UUID
) -> frozenset[str]:
    """The admin's platform permissions, read once per request."""
    return await platform_permissions(db, admin_id, registry)


async def _pseudonyms(
    db: AsyncSession, held: Collection[str], filters: AuditEventFilters
) -> crud.Pseudonyms | None:
    """The actor and target filters as pseudonyms; None if one names no one.

    Raises:
        PermissionDeniedError: A user filter without `audit:subject.read`.
    """
    if filters.actor is None and filters.target is None:
        return crud.Pseudonyms(None, None)
    if SUBJECT_READ not in held:
        count_denied(SUBJECT_READ)
        raise PermissionDeniedError
    found: list[uuid.UUID | None] = []
    for user_id in (filters.actor, filters.target):
        if user_id is None:
            found.append(None)
            continue
        pseudonym = await find_audit_pseudonym(db, user_id)
        if pseudonym is None:
            return None
        found.append(pseudonym)
    return crud.Pseudonyms(found[0], found[1])


@dataclass(slots=True)
class _Ref:
    role: RefRole
    key: str | None
    kind: EntityKind | None
    id: str | None
    pseudonym: str | None


def _uuid_or_none(value: str | None) -> uuid.UUID | None:
    if value is None:
        return None
    try:
        return uuid.UUID(value)
    except ValueError:
        return None


def _user_ref(
    role: RefRole,
    pseudonym: uuid.UUID | None,
    kind: EntityKind | None,
    users: Mapping[uuid.UUID, uuid.UUID],
) -> _Ref:
    user_id = users.get(pseudonym) if pseudonym is not None else None
    return _Ref(
        role,
        None,
        kind,
        str(user_id) if user_id is not None else None,
        str(pseudonym) if pseudonym is not None else None,
    )


def _refs_of(
    event: AuditEvent, registry: Registry, users: Mapping[uuid.UUID, uuid.UUID]
) -> list[_Ref]:
    """Actor, target, organization and the declared detail keys of one event."""
    refs: list[_Ref] = []
    if event.actor_pseudonym is not None:
        refs.append(
            _user_ref(
                RefRole.ACTOR,
                event.actor_pseudonym,
                registry.audit_columns.get("actor"),
                users,
            )
        )
    if event.target_ref is not None:
        if event.target_type == USER_TARGET:
            refs.append(
                _user_ref(
                    RefRole.TARGET,
                    _uuid_or_none(event.target_ref),
                    registry.audit_columns.get("target"),
                    users,
                )
            )
        else:
            refs.append(_Ref(RefRole.TARGET, None, None, event.target_ref, None))
    if event.org_id is not None:
        refs.append(
            _Ref(
                RefRole.ORG,
                None,
                registry.audit_columns.get("org"),
                str(event.org_id),
                None,
            )
        )
    module = _module_of(event.event_type)
    for key in sorted(event.details):
        ref = registry.audit_refs.get((module, key))
        value = event.details[key]
        if ref is not None and isinstance(value, str):
            refs.append(
                _Ref(RefRole.DETAIL, key, registry.entities[ref.kind], value, None)
            )
    return refs


async def _labels(
    db: AsyncSession, refs: Sequence[_Ref], held: Collection[str]
) -> dict[str, Mapping[str, EntityLabel]]:
    """Labels by kind name; one resolver call per kind the admin may read."""
    wanted: dict[str, tuple[EntityKind, set[str]]] = {}
    for ref in refs:
        kind = ref.kind
        if kind is None or kind.resolve is None or ref.id is None:
            continue
        if kind.read_permission not in held:
            continue
        wanted.setdefault(kind.name, (kind, set()))[1].add(ref.id)
    labels: dict[str, Mapping[str, EntityLabel]] = {}
    for name, (kind, ids) in wanted.items():
        if kind.resolve is not None:
            labels[name] = await kind.resolve(db, sorted(ids))
    return labels


async def _items(
    db: AsyncSession,
    registry: Registry,
    held: Collection[str],
    events: Sequence[AuditEvent],
) -> list[AuditEventItem]:
    """The search's view of `events`, with references and their labels."""
    users: Mapping[uuid.UUID, uuid.UUID] = {}
    if SUBJECT_READ in held:
        pseudonyms = {e.actor_pseudonym for e in events if e.actor_pseudonym}
        pseudonyms |= {
            parsed
            for e in events
            if e.target_type == USER_TARGET
            and (parsed := _uuid_or_none(e.target_ref)) is not None
        }
        users = await crud.users_of_pseudonyms(db, pseudonyms)
    refs = [_refs_of(event, registry, users) for event in events]
    labels = await _labels(db, [ref for row in refs for ref in row], held)
    failure_types = registry.audit_failure_types
    return [
        AuditEventItem(
            id=event.id,
            occurred_at=event.occurred_at,
            event_type=event.event_type,
            module=_module_of(event.event_type),
            outcome=Outcome.FAILURE
            if _is_failure(event, failure_types)
            else Outcome.SUCCESS,
            actor_type=event.actor_type,
            org_id=event.org_id,
            request_id=event.request_id,
            sealed=event.seq is not None,
            details=dict(event.details),
            refs=[_ref_item(ref, labels) for ref in row],
        )
        for event, row in zip(events, refs, strict=True)
    ]


def _ref_item(
    ref: _Ref, labels: Mapping[str, Mapping[str, EntityLabel]]
) -> AuditRefItem:
    found = None
    gone = False
    if ref.kind is not None and ref.id is not None and ref.kind.name in labels:
        found = labels[ref.kind.name].get(ref.id)
        gone = found is None
    return AuditRefItem(
        role=ref.role,
        key=ref.key,
        kind=ref.kind.name if ref.kind is not None else None,
        id=ref.id,
        pseudonym=ref.pseudonym,
        label=found.label if found is not None else None,
        description=found.description if found is not None else None,
        gone=gone,
    )


async def list_events(
    db: AsyncSession,
    registry: Registry,
    admin_id: uuid.UUID,
    filters: AuditEventFilters,
    page: SortedPageParams,
) -> AuditEventPage:
    """One page of the search, its references labelled where the admin may.

    Args:
        db: The request's session.
        registry: The app's registry (failure types, entity kinds).
        admin_id: The admin; the labels and user ids depend on what they hold.
        filters: The search's filters.
        page: Order, cursor and size.

    Returns:
        The page, its cursor and the count up to `crud.TOTAL_CAP`.

    Raises:
        PermissionDeniedError: An actor or target filter without
            `audit:subject.read`.
    """
    held = await _held(db, registry, admin_id)
    pseudonyms = await _pseudonyms(db, held, filters)
    if pseudonyms is None:
        return AuditEventPage(items=[], next_cursor=None, total=0, total_capped=False)
    rows, total = await crud.list_events(
        db,
        page,
        filters,
        pseudonyms=pseudonyms,
        failure_types=registry.audit_failure_types,
    )
    return AuditEventPage(
        items=await _items(db, registry, held, rows.rows),
        next_cursor=rows.next_cursor,
        total=min(total, crud.TOTAL_CAP),
        total_capped=total > crud.TOTAL_CAP,
    )


def bucket_count(start: datetime, end: datetime, width: timedelta) -> int:
    """How many buckets of `width` the half-open range `start` to `end` touches."""
    origin = crud.HISTOGRAM_ORIGIN
    first = (start - origin) // width
    last = (end - origin - timedelta(microseconds=1)) // width
    return last - first + 1


async def histogram(
    db: AsyncSession,
    registry: Registry,
    admin_id: uuid.UUID,
    filters: AuditEventFilters,
    bucket: Bucket,
) -> HistogramResponse:
    """Events, failures and events per module in each bucket that has any.

    Raises:
        PermissionDeniedError: An actor or target filter without
            `audit:subject.read`.
    """
    held = await _held(db, registry, admin_id)
    pseudonyms = await _pseudonyms(db, held, filters)
    if pseudonyms is None:
        return HistogramResponse(bucket=bucket, buckets=[])
    rows = await crud.histogram(
        db,
        filters,
        pseudonyms=pseudonyms,
        failure_types=registry.audit_failure_types,
        width=bucket.width,
    )
    buckets: dict[datetime, HistogramBucket] = {}
    for row in rows:
        found = buckets.setdefault(
            row.start,
            HistogramBucket(start=row.start, count=0, failures=0, by_module={}),
        )
        found.count += row.count
        found.failures += row.failures
        found.by_module[row.module] = row.count
    return HistogramResponse(bucket=bucket, buckets=list(buckets.values()))


async def get_event(
    db: AsyncSession, registry: Registry, admin_id: uuid.UUID, event_id: uuid.UUID
) -> AuditEventDetail:
    """One event with its chain columns and a fresh check of its hash.

    Raises:
        AuditEventNotFoundError: No event has this id.
    """
    found = await crud.get_event_with_integrity(db, event_id)
    if found is None:
        raise AuditEventNotFoundError
    held = await _held(db, registry, admin_id)
    event = found.event
    (item,) = await _items(db, registry, held, [event])
    if event.seq is None:
        integrity = "unsealed"
    else:
        integrity = "ok" if found.intact else "mismatch"
    return AuditEventDetail(
        **item.model_dump(),
        chain=event.chain,
        seq=event.seq,
        prev_hash=event.prev_hash,
        row_hash=event.row_hash,
        sealed_at=event.sealed_at,
        integrity=integrity,
        has_client_data=found.has_client_data,
    )


async def get_client_data(
    db: AsyncSession,
    admin_id: uuid.UUID,
    event_id: uuid.UUID,
    ip_address: str | None,
) -> ClientDataResponse:
    """The client address, user agent and reason text of an event; audited.

    Records `audit.client_data_read` (the admin, the event's target user,
    the event id) and commits, so the answer exists only with its record.
    See documentation/audit.md#reading-client-data.

    Args:
        db: The request's session.
        admin_id: The admin who reads.
        event_id: The event whose client data is read.
        ip_address: The admin's client address.

    Returns:
        The address, user agent and reason text.

    Raises:
        ClientDataNotFoundError: The event has none (never stored, aged
            out, or the event does not exist).
    """
    row = await crud.get_client_data(db, event_id)
    if row is None:
        raise ClientDataNotFoundError
    await record_audit(
        db,
        AuditEventType.CLIENT_DATA_READ.event_type,
        actor_type=ActorType.ADMIN,
        actor_user_id=admin_id,
        target_user_id=row.target_user_id,
        details={"event_id": str(event_id)},
        ip_address=ip_address,
    )
    await db.commit()
    logger.info("audit.client_data_read", user_id=str(admin_id), event_id=str(event_id))
    return ClientDataResponse(
        ip_address=row.ip_address, user_agent=row.user_agent, reason=row.reason
    )


def event_types(registry: Registry) -> EventTypesResponse:
    """Every registered event type: the core's first, then by module order."""
    order = [CORE_MODULE, *(module.name for module in registry.modules)]
    by_module: dict[str, list[EventTypeItem]] = {}
    for event_type in sorted(registry.audit_event_types):
        module, _, value = event_type.partition(".")
        by_module.setdefault(module, []).append(
            EventTypeItem(
                event_type=event_type,
                value=value,
                # `core.chain_verified` fails only when it found problems;
                # each event's `outcome` says so.
                failure=event_type in registry.audit_failure_types,
            )
        )
    return EventTypesResponse(
        modules=[
            EventTypeModule(module=module, types=by_module[module])
            for module in order
            if module in by_module
        ]
    )


@dataclass(frozen=True, slots=True)
class _Verification:
    """A `core.chain_verified` event, read back."""

    event: AuditEvent
    first: date
    last: date
    problems: int
    first_problem: str | None
    # None when the event does not say which days broke.
    problem_days: dict[date, int] | None


def _read_verification(event: AuditEvent) -> _Verification | None:
    """The verification an event records; None if its details are not one."""
    details = event.details
    try:
        first = date.fromisoformat(str(details["first"]))
        last = date.fromisoformat(str(details["last"]))
    except KeyError, ValueError:
        return None
    problems = details.get("problems")
    if type(problems) is not int:
        return None
    first_problem = details.get("first_problem")
    return _Verification(
        event,
        first,
        last,
        problems,
        first_problem if isinstance(first_problem, str) else None,
        _problem_days(details.get("problem_days")),
    )


def _problem_days(value: object) -> dict[date, int] | None:
    """`YYYY-MM-DD:n,...` as written by `chain_verified_details`."""
    if not isinstance(value, str):
        return None
    days: dict[date, int] = {}
    for part in filter(None, value.split(",")):
        day, _, count = part.partition(":")
        try:
            days[date.fromisoformat(day)] = int(count)
        except ValueError:
            return None
    return days


async def chain_status(db: AsyncSession, retention_days: int) -> ChainStatusResponse:
    """The open chain, the sealer's backlog and the newest verification."""
    newest = await crud.newest_chain(db)
    unsealed, oldest_age = await crud.unsealed(db)
    is_open = newest is not None and not newest.closed
    latest = await crud.latest_verification(db)
    verification = _read_verification(latest) if latest is not None else None
    return ChainStatusResponse(
        open=OpenChain(
            chain=newest.chain if newest is not None and is_open else None,
            last_seq=newest.last_seq if newest is not None and is_open else 0,
            unsealed=unsealed,
            oldest_unsealed_age_seconds=oldest_age,
        ),
        last_verification=LastVerification(
            event_id=verification.event.id,
            occurred_at=verification.event.occurred_at,
            actor_type=verification.event.actor_type,
            first=verification.first,
            last=verification.last,
            problems=verification.problems,
            first_problem=verification.first_problem,
        )
        if verification is not None
        else None,
        retention_days=retention_days,
    )


type _DayStatus = Literal["ok", "broken", "unchecked"]


def _day_result(
    day: date, verifications: Sequence[_Verification]
) -> tuple[_DayStatus, int]:
    """Status and problems of a past day by the newest verification covering it."""
    for verification in verifications:
        if not verification.first <= day <= verification.last:
            continue
        if verification.problem_days is None:
            broken = verification.problems > 0
            return ("broken", verification.problems) if broken else ("ok", 0)
        problems = verification.problem_days.get(day, 0)
        return ("broken", problems) if problems else ("ok", 0)
    return "unchecked", 0


async def chain_days(db: AsyncSession, first: date, last: date) -> ChainDaysResponse:
    """Each day from `first` to `last` (up to today), oldest first.

    A closed day's status is what the newest verification covering it
    found: the sealer's own, or an admin's. Today's chain is `open`.
    """
    today = (await database_now(db)).astimezone(UTC).date()
    last = min(last, today)
    if first > last:
        return ChainDaysResponse(days=[])
    checkpoints = {row.chain: row for row in await crud.checkpoints(db, first, last)}
    verifications = [
        found
        for event in await crud.verifications_covering(
            db, first, last, limit=VERIFICATIONS_READ
        )
        if (found := _read_verification(event)) is not None
    ]
    newest = await crud.newest_chain(db)
    days: list[ChainDay] = []
    day = first
    while day <= last:
        checkpoint = checkpoints.get(day)
        if day == today and checkpoint is None:
            open_seq = (
                newest.last_seq
                if newest is not None and newest.chain == today and not newest.closed
                else None
            )
            days.append(
                ChainDay(
                    day=day,
                    last_seq=open_seq,
                    closed_at=None,
                    status="open",
                    problems=0,
                )
            )
        else:
            status, problems = _day_result(day, verifications)
            days.append(
                ChainDay(
                    day=day,
                    last_seq=checkpoint.last_seq if checkpoint else None,
                    closed_at=checkpoint.closed_at if checkpoint else None,
                    status=status,
                    problems=problems,
                )
            )
        day += timedelta(days=1)
    return ChainDaysResponse(days=days)


async def verify(
    db: AsyncSession, admin_id: uuid.UUID, body: CreateVerificationRequest
) -> VerificationResponse:
    """Verify the chains of a range of days and record it as `core.chain_verified`.

    The event is written in this transaction, so a verification exists in
    the trail exactly when its answer does. See
    documentation/audit.md#verification-events.
    """
    problems = await verify_chains(db, body.first, body.last)
    event_id = await record_chain_verified(
        db,
        body.first,
        body.last,
        problems,
        actor_type=ActorType.ADMIN,
        actor_user_id=admin_id,
    )
    await db.commit()
    logger.info(
        "audit.chain_verified",
        user_id=str(admin_id),
        first=body.first.isoformat(),
        last=body.last.isoformat(),
        problems=len(problems),
    )
    return VerificationResponse(
        event_id=event_id,
        first=body.first,
        last=body.last,
        ok=not problems,
        problems=[
            VerificationProblem(chain=p.chain, seq=p.seq, problem=p.problem)
            for p in problems[:PROBLEMS_SHOWN]
        ],
    )
