"""Queries of the audit module on the core's audit tables; read only, no commits."""

import uuid
from collections.abc import Collection, Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Any, NamedTuple

from sqlalchemy import (
    ColumnElement,
    DateTime,
    Interval,
    Select,
    String,
    and_,
    cast,
    func,
    literal,
    literal_column,
    not_,
    or_,
    select,
)
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import (
    USER_TARGET,
    AuditCheckpoint,
    AuditEvent,
    AuditEventPii,
    AuditSubject,
    CoreAuditEvent,
    PageRows,
    SortColumn,
    SortedPageParams,
    paginate_sorted,
)
from app.modules.audit.schemas import AuditEventFilters, Outcome

# The count of the list stops here: counting millions of rows on every page
# would cost more than the page (OWASP API4).
TOTAL_CAP = 10_000
CHAIN_VERIFIED = CoreAuditEvent.CHAIN_VERIFIED.event_type
EVENT_SORT_COLUMNS = {"occurred_at": SortColumn(AuditEvent.occurred_at)}
# `date_bin` origin: buckets start at whole minutes, hours and UTC days.
HISTOGRAM_ORIGIN = datetime(2000, 1, 1, tzinfo=UTC)


class Pseudonyms(NamedTuple):
    """The actor and target filters as stored: pseudonyms, not user ids."""

    actor: uuid.UUID | None
    target: uuid.UUID | None


class HistogramRow(NamedTuple):
    """The events of one module in one bucket."""

    start: datetime
    module: str
    count: int
    failures: int


class EventIntegrity(NamedTuple):
    """An event, whether its hash still matches, and whether it has client data."""

    event: AuditEvent
    intact: bool | None
    has_client_data: bool


class ClientData(NamedTuple):
    """The client data of an event, and the user the event is about."""

    ip_address: str | None
    user_agent: str | None
    reason: str | None
    # None when the event names no user, or the user was forgotten.
    target_user_id: uuid.UUID | None


class OpenChainState(NamedTuple):
    """The newest sealed chain and its last `seq`."""

    chain: date
    last_seq: int
    closed: bool


def failure_condition(failure_types: Collection[str]) -> ColumnElement[bool]:
    """The events that record a failure.

    A declared failure type, or a verification that found a problem (any
    `problems` but 0 counts, so a row changed to something odd shows too).
    """
    verified_broken = and_(
        AuditEvent.event_type == CHAIN_VERIFIED,
        not_(AuditEvent.details.contains({"problems": 0})),
    )
    if not failure_types:
        return verified_broken
    return or_(AuditEvent.event_type.in_(sorted(failure_types)), verified_broken)


def _module_condition(module: str) -> ColumnElement[bool]:
    return AuditEvent.event_type.startswith(f"{module}.", autoescape=True)


def _filtered[T: Select[*tuple[Any, ...]]](
    statement: T,
    filters: AuditEventFilters,
    pseudonyms: Pseudonyms,
    failure_types: Collection[str],
) -> T:
    """`statement` narrowed by every filter given."""
    if filters.event_types:
        statement = statement.where(AuditEvent.event_type.in_(filters.event_types))
    if filters.modules:
        statement = statement.where(
            or_(*(_module_condition(module) for module in filters.modules))
        )
    if filters.actor_types:
        statement = statement.where(AuditEvent.actor_type.in_(filters.actor_types))
    if set(filters.outcomes) == {Outcome.FAILURE}:
        statement = statement.where(failure_condition(failure_types))
    elif set(filters.outcomes) == {Outcome.SUCCESS}:
        statement = statement.where(not_(failure_condition(failure_types)))
    if filters.actor is not None:
        statement = statement.where(AuditEvent.actor_pseudonym == pseudonyms.actor)
    if filters.target is not None:
        statement = statement.where(
            AuditEvent.target_type == USER_TARGET,
            AuditEvent.target_ref == str(pseudonyms.target),
        )
    if filters.org_id is not None:
        statement = statement.where(AuditEvent.org_id == filters.org_id)
    if filters.request_id is not None:
        statement = statement.where(AuditEvent.request_id == filters.request_id)
    return statement.where(*_sealed_and_time(filters))


def _sealed_and_time(filters: AuditEventFilters) -> list[ColumnElement[bool]]:
    """The `sealed` filter and the half-open time range, for those given."""
    conditions: list[ColumnElement[bool]] = []
    # `seq` rather than `row_hash`: a CHECK keeps the chain columns null
    # together, and `seq IS NULL` is the predicate of `ix_audit_events_unsealed`.
    if filters.sealed is not None:
        conditions.append(
            AuditEvent.seq.is_not(None) if filters.sealed else AuditEvent.seq.is_(None)
        )
    if filters.occurred_from is not None:
        conditions.append(AuditEvent.occurred_at >= filters.occurred_from)
    if filters.occurred_to is not None:
        conditions.append(AuditEvent.occurred_at < filters.occurred_to)
    return conditions


async def list_events(
    db: AsyncSession,
    page: SortedPageParams,
    filters: AuditEventFilters,
    *,
    pseudonyms: Pseudonyms,
    failure_types: Collection[str],
) -> tuple[PageRows[AuditEvent], int]:
    """One page of events in the requested order, and the count up to `TOTAL_CAP + 1`.

    Returns:
        The page and the number of matches, at most `TOTAL_CAP + 1`.
    """
    statement = _filtered(select(AuditEvent), filters, pseudonyms, failure_types)
    counted = select(func.count()).select_from(
        statement.order_by(None).limit(TOTAL_CAP + 1).subquery()
    )
    total = int(await db.scalar(counted) or 0)
    rows = await paginate_sorted(
        db, statement, key=AuditEvent.id, page=page, columns=EVENT_SORT_COLUMNS
    )
    return rows, total


async def histogram(
    db: AsyncSession,
    filters: AuditEventFilters,
    *,
    pseudonyms: Pseudonyms,
    failure_types: Collection[str],
    width: timedelta,
) -> list[HistogramRow]:
    """Events and failures per bucket of `width` and per module, oldest first."""
    start = func.date_bin(
        literal(width, Interval()),
        AuditEvent.occurred_at,
        literal(HISTOGRAM_ORIGIN, DateTime(timezone=True)),
        type_=DateTime(timezone=True),
    )
    module = func.split_part(AuditEvent.event_type, ".", 1, type_=String())
    statement = _filtered(
        select(
            start.label("start"),
            module.label("module"),
            func.count().label("count"),
            func.count().filter(failure_condition(failure_types)).label("failures"),
        ),
        filters,
        pseudonyms,
        failure_types,
    )
    # By position: each bound parameter is its own placeholder, so PostgreSQL
    # would not see the expressions in SELECT and GROUP BY as equal.
    statement = statement.group_by(literal_column("1"), literal_column("2")).order_by(
        literal_column("1"), literal_column("2")
    )
    result = await db.execute(statement)
    return [
        HistogramRow(row.start, row.module, row.count, row.failures) for row in result
    ]


async def get_event_with_integrity(
    db: AsyncSession, event_id: uuid.UUID
) -> EventIntegrity | None:
    """The event, whether its hash matches (None if unsealed), and its client data."""
    # `audit_row_hash(prev, row)` takes the whole row; the table name stands
    # for it in SQL.
    intact = (
        func.audit_row_hash(
            AuditEvent.prev_hash,
            literal_column(AuditEvent.__tablename__),
            type_=String(),
        )
        == AuditEvent.row_hash
    )
    has_client_data = (
        select(AuditEventPii.event_id).where(AuditEventPii.event_id == AuditEvent.id)
    ).exists()
    row = (
        await db.execute(
            select(
                AuditEvent, intact.label("intact"), has_client_data.label("pii")
            ).where(AuditEvent.id == event_id)
        )
    ).one_or_none()
    if row is None:
        return None
    return EventIntegrity(row[0], row.intact, bool(row.pii))


async def get_client_data(db: AsyncSession, event_id: uuid.UUID) -> ClientData | None:
    """The client data and reason text of an event and its target user, or None."""
    row = (
        await db.execute(
            select(
                AuditEventPii.ip_address,
                AuditEventPii.user_agent,
                AuditEventPii.reason,
                AuditSubject.user_id,
            )
            .join(AuditEvent, AuditEvent.id == AuditEventPii.event_id)
            .outerjoin(
                AuditSubject,
                and_(
                    AuditEvent.target_type == USER_TARGET,
                    cast(AuditSubject.pseudonym, String) == AuditEvent.target_ref,
                ),
            )
            .where(AuditEventPii.event_id == event_id)
        )
    ).one_or_none()
    if row is None:
        return None
    return ClientData(row.ip_address, row.user_agent, row.reason, row.user_id)


async def users_of_pseudonyms(
    db: AsyncSession, pseudonyms: Collection[uuid.UUID]
) -> dict[uuid.UUID, uuid.UUID]:
    """The user of each pseudonym that still names one."""
    if not pseudonyms:
        return {}
    rows = await db.execute(
        select(AuditSubject.pseudonym, AuditSubject.user_id).where(
            AuditSubject.pseudonym.in_(pseudonyms)
        )
    )
    return {row.pseudonym: row.user_id for row in rows}


async def newest_chain(db: AsyncSession) -> OpenChainState | None:
    """The newest chain with sealed rows, its last `seq`, and whether it is closed."""
    row = (
        await db.execute(
            select(AuditEvent.chain, AuditEvent.seq)
            .where(AuditEvent.seq.is_not(None))
            .order_by(AuditEvent.chain.desc(), AuditEvent.seq.desc())
            .limit(1)
        )
    ).one_or_none()
    if row is None or row.chain is None or row.seq is None:
        return None
    closed = await db.scalar(
        select(AuditCheckpoint.chain).where(AuditCheckpoint.chain == row.chain)
    )
    return OpenChainState(row.chain, row.seq, closed is not None)


async def unsealed(db: AsyncSession) -> tuple[int, float | None]:
    """The number of unsealed events and the age of the oldest in seconds."""
    row = (
        await db.execute(
            select(
                func.count(),
                func.extract("epoch", func.now() - func.min(AuditEvent.occurred_at)),
            ).where(AuditEvent.seq.is_(None))
        )
    ).one()
    count, age = row
    return int(count), float(age) if age is not None else None


async def latest_verification(db: AsyncSession) -> AuditEvent | None:
    """The newest `core.chain_verified` event."""
    return await db.scalar(
        select(AuditEvent)
        .where(AuditEvent.event_type == CHAIN_VERIFIED)
        .order_by(AuditEvent.occurred_at.desc(), AuditEvent.id.desc())
        .limit(1)
    )


async def verifications_covering(
    db: AsyncSession, first: date, last: date, *, limit: int
) -> Sequence[AuditEvent]:
    """The newest `core.chain_verified` events whose range meets `first` to `last`."""
    first_day = func.jsonb_extract_path_text(AuditEvent.details, "first")
    last_day = func.jsonb_extract_path_text(AuditEvent.details, "last")
    rows = await db.scalars(
        select(AuditEvent)
        .where(
            AuditEvent.event_type == CHAIN_VERIFIED,
            # ISO dates compare as text in date order.
            first_day <= last.isoformat(),
            last_day >= first.isoformat(),
        )
        .order_by(AuditEvent.occurred_at.desc(), AuditEvent.id.desc())
        .limit(limit)
    )
    return rows.all()


async def checkpoints(
    db: AsyncSession, first: date, last: date
) -> Sequence[AuditCheckpoint]:
    """The checkpoints of the days `first` to `last`."""
    rows = await db.scalars(
        select(AuditCheckpoint).where(
            AuditCheckpoint.chain >= first, AuditCheckpoint.chain <= last
        )
    )
    return rows.all()
