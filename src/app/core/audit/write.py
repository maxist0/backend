"""Writing an audit event in the caller's transaction.

The request only inserts; the sealer chains the row a few seconds later.
See documentation/audit.md#writing-an-event.
"""

import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass

import structlog
from sqlalchemy import insert, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit.models import (
    ActorType,
    AuditEvent,
    AuditEventPii,
    AuditSubject,
    AuditValue,
)

# `<module>.<value>`, as the registry builds it from `Module.audit_events`.
_EVENT_TYPE = re.compile(r"[a-z][a-z0-9_]*\.[a-z][a-z0-9_.]*")
_EVENT_TYPE_MAX_LENGTH = 128
# Column sizes of `audit_event_pii`; header values are client-controlled.
_IP_MAX_LENGTH = 45
_USER_AGENT_MAX_LENGTH = 512

USER_TARGET = "user"


@dataclass(frozen=True, slots=True)
class Actor:
    """Who causes a change that is audited.

    Attributes:
        actor_type: `SYSTEM` for the CLI and jobs, `ADMIN` or `USER` for a
            person.
        user_id: The person's user id; required for `USER`.
    """

    actor_type: ActorType
    user_id: uuid.UUID | None = None


SYSTEM_ACTOR = Actor(ActorType.SYSTEM)


async def audit_pseudonym(db: AsyncSession, user_id: uuid.UUID) -> uuid.UUID:
    """Return the user's audit pseudonym, creating it on first use.

    Two first events of one user in parallel: the second insert waits for
    the first transaction and then reads its row.
    """
    query = select(AuditSubject.pseudonym).where(AuditSubject.user_id == user_id)
    pseudonym = await db.scalar(query)
    if pseudonym is not None:
        return pseudonym
    await db.execute(
        pg_insert(AuditSubject)
        .values(pseudonym=uuid.uuid4(), user_id=user_id)
        .on_conflict_do_nothing(index_elements=[AuditSubject.user_id])
    )
    pseudonym = await db.scalar(query)
    if pseudonym is None:  # pragma: no cover - the insert or its conflict made one
        raise RuntimeError("audit subject missing after its insert")
    return pseudonym


async def find_audit_pseudonym(
    db: AsyncSession, user_id: uuid.UUID
) -> uuid.UUID | None:
    """Return the user's audit pseudonym, or None if the user has none.

    Unlike `audit_pseudonym` it never creates one, so a search for a user
    leaves no trace in `audit_subjects`.
    """
    return await db.scalar(
        select(AuditSubject.pseudonym).where(AuditSubject.user_id == user_id)
    )


async def record_audit(  # noqa: PLR0913 - every argument is a column of the event
    db: AsyncSession,
    event_type: str,
    *,
    actor_type: ActorType,
    actor_user_id: uuid.UUID | None = None,
    target_user_id: uuid.UUID | None = None,
    org_id: uuid.UUID | None = None,
    details: Mapping[str, AuditValue] | None = None,
    ip_address: str | None = None,
    user_agent: str | None = None,
) -> uuid.UUID:
    """Add an audit event to the caller's transaction; the caller commits.

    A rollback drops the event with the rest of the transaction. Users are
    stored as pseudonyms; the client address and user agent go into
    `audit_event_pii`, outside the hash.

    Args:
        db: The caller's session.
        event_type: `<module>.<value>` of a type in `Module.audit_events`.
        actor_type: Who caused the event.
        actor_user_id: The acting user; required for `ActorType.USER`.
        target_user_id: The user the event is about.
        org_id: The organization the event belongs to.
        details: Flat values without personal data (ids, counts, reasons).
        ip_address: The client address of the request.
        user_agent: The request's `User-Agent`; cut to 512 characters.

    Returns:
        The event id.

    Raises:
        ValueError: A malformed event type, or a user actor without a user.
    """
    if len(event_type) > _EVENT_TYPE_MAX_LENGTH or not _EVENT_TYPE.fullmatch(
        event_type
    ):
        raise ValueError(f"malformed audit event type {event_type!r}")
    if actor_type is ActorType.USER and actor_user_id is None:
        raise ValueError("a user actor needs actor_user_id")

    pseudonyms: dict[uuid.UUID, uuid.UUID] = {}
    for user_id in (actor_user_id, target_user_id):
        if user_id is not None and user_id not in pseudonyms:
            pseudonyms[user_id] = await audit_pseudonym(db, user_id)

    event_id = uuid.uuid7()
    # Only the columns `app_rw` may insert; the database sets `occurred_at`.
    await db.execute(
        insert(AuditEvent).values(
            id=event_id,
            actor_type=actor_type,
            actor_pseudonym=pseudonyms.get(actor_user_id)
            if actor_user_id is not None
            else None,
            org_id=org_id,
            event_type=event_type,
            target_type=USER_TARGET if target_user_id is not None else None,
            target_ref=str(pseudonyms[target_user_id])
            if target_user_id is not None
            else None,
            request_id=structlog.contextvars.get_contextvars().get("request_id"),
            details=dict(details or {}),
        )
    )
    if ip_address is not None or user_agent is not None:
        await db.execute(
            insert(AuditEventPii).values(
                event_id=event_id,
                ip_address=ip_address[:_IP_MAX_LENGTH] if ip_address else None,
                user_agent=user_agent[:_USER_AGENT_MAX_LENGTH] if user_agent else None,
            )
        )
    return event_id
