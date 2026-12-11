"""Sealing, verifying and pruning the audit chains through their SQL functions.

The functions themselves are in the migration that created the tables; the
design is in documentation/audit.md#the-chain.
"""

import uuid
from dataclasses import dataclass
from datetime import date

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.audit.models import AuditEvent
from app.core.logging import get_logger

logger = get_logger(__name__)

# `prev_hash` of the first row ever sealed.
GENESIS_HASH = "0" * 64


@dataclass(frozen=True, slots=True)
class SealRound:
    """What one call of `audit_seal()` did."""

    sealed: int
    # The open chain (today) after the round, and its head.
    chain: date | None
    last_seq: int
    head_hash: str | None
    # Past days the round closed with a checkpoint, oldest first.
    closed: tuple[date, ...]


@dataclass(frozen=True, slots=True)
class ChainProblem:
    """A place where a chain does not verify."""

    chain: date
    seq: int | None
    problem: str


@dataclass(frozen=True, slots=True)
class SealReport:
    """What `seal_pending` did over all its rounds."""

    sealed: int
    closed: tuple[date, ...]
    problems: tuple[ChainProblem, ...]


async def seal_round(db: AsyncSession, *, limit: int) -> SealRound:
    """Chain up to `limit` unsealed events and close past days; commits.

    `audit_seal()` takes a transaction-level advisory lock, so a second
    sealer running at the same time seals nothing.
    """
    row = (
        await db.execute(
            text(
                "SELECT sealed_count, open_chain, open_seq, open_head, closed_chains "
                "FROM audit_seal(:limit)"
            ),
            {"limit": limit},
        )
    ).one()
    await db.commit()
    return SealRound(
        sealed=row.sealed_count,
        chain=row.open_chain,
        last_seq=row.open_seq or 0,
        head_hash=row.open_head,
        closed=tuple(row.closed_chains or ()),
    )


async def verify_chains(
    db: AsyncSession, first: date, last: date
) -> list[ChainProblem]:
    """Recompute the chains of the days `first` to `last` and list what is broken.

    Checks the order without gaps, every `prev_hash` and `row_hash`, the link
    to the previous day, and each closed day against its checkpoint.

    Returns:
        The problems in chain order; empty if every chain verifies.
    """
    rows = (
        await db.execute(
            text(
                "SELECT bad_chain, bad_seq, problem "
                "FROM audit_verify(CAST(:first AS date), CAST(:last AS date))"
            ),
            {"first": first, "last": last},
        )
    ).all()
    return [ChainProblem(row.bad_chain, row.bad_seq, row.problem) for row in rows]


async def seal_pending(
    session_factory: async_sessionmaker[AsyncSession], *, batch_size: int
) -> SealReport:
    """Seal every unsealed event, batch by batch, and verify each closed day.

    Logs the open chain's head after a round that sealed rows, so the log
    stream holds every head outside the database
    (documentation/audit.md#checkpoints).
    """
    sealed = 0
    closed: list[date] = []
    while True:
        async with session_factory() as db:
            result = await seal_round(db, limit=batch_size)
        sealed += result.sealed
        closed.extend(result.closed)
        if result.sealed:
            logger.info(
                "audit.sealed",
                chain=result.chain.isoformat() if result.chain else None,
                last_seq=result.last_seq,
                head_hash=result.head_hash,
                sealed=result.sealed,
            )
        if result.sealed < batch_size:
            break

    problems: list[ChainProblem] = []
    for day in closed:
        async with session_factory() as db:
            found = await verify_chains(db, day, day)
            checkpoint = (
                await db.execute(
                    text(
                        "SELECT last_seq, head_hash FROM audit_checkpoints "
                        "WHERE chain = :day"
                    ),
                    {"day": day},
                )
            ).one()
        logger.info(
            "audit.chain_closed",
            chain=day.isoformat(),
            last_seq=checkpoint.last_seq,
            head_hash=checkpoint.head_hash,
        )
        for problem in found:
            logger.error(
                "audit.chain_broken",
                chain=problem.chain.isoformat(),
                seq=problem.seq,
                problem=problem.problem,
            )
        problems.extend(found)
    return SealReport(sealed=sealed, closed=tuple(closed), problems=tuple(problems))


async def oldest_unsealed_age(db: AsyncSession) -> float:
    """Seconds since the oldest unsealed event occurred (0 if none)."""
    oldest = await db.scalar(
        select(func.extract("epoch", func.now() - AuditEvent.occurred_at))
        .where(AuditEvent.seq.is_(None))
        .order_by(AuditEvent.id)
        .limit(1)
    )
    return float(oldest) if oldest is not None else 0.0


async def prune_chains(db: AsyncSession, keep_days: int) -> int:
    """Delete the closed chains older than `keep_days` days; commits.

    The checkpoints stay, so the next chain still verifies. The SQL function
    refuses fewer than 365 days.

    Returns:
        The number of deleted events.
    """
    deleted = await db.scalar(
        text("SELECT audit_prune(:keep_days)"), {"keep_days": keep_days}
    )
    await db.commit()
    return int(deleted or 0)


async def purge_pii(db: AsyncSession, keep_days: int) -> int:
    """Delete client addresses and user agents older than `keep_days`; commits.

    Returns:
        The number of deleted rows.
    """
    deleted = await db.scalar(
        text("SELECT audit_purge_pii(:keep_days)"), {"keep_days": keep_days}
    )
    await db.commit()
    return int(deleted or 0)


async def forget_audit_subject(db: AsyncSession, user_id: uuid.UUID) -> bool:
    """Unlink a user from the trail in the caller's transaction; no commit.

    Deletes the user's pseudonym row and the client data of the events the
    user caused. The events and the chains stay valid: they hold only the
    pseudonym, which then names no one.

    Returns:
        False if the user had no audit pseudonym.
    """
    forgotten = await db.scalar(
        text("SELECT audit_forget_subject(:user_id)"), {"user_id": user_id}
    )
    return bool(forgotten)
