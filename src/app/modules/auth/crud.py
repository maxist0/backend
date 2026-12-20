"""Queries of the auth module: login challenges waiting for their MFA code.

No function commits or rolls back: the calling service owns the transaction.
"""

import uuid
from datetime import datetime
from typing import NamedTuple

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.auth.models import LoginChallenge
from app.modules.users.models import LoginMethod, SessionAudience


class ChallengeAttempt(NamedTuple):
    """A counted attempt on a live challenge."""

    id: uuid.UUID
    user_id: uuid.UUID
    password_changed_at: datetime | None
    login_method: LoginMethod | None


async def create_login_challenge(db: AsyncSession, challenge: LoginChallenge) -> None:
    """Add a login challenge to the session."""
    db.add(challenge)


async def take_challenge_attempt(
    db: AsyncSession, token_hash: str, max_attempts: int, audience: SessionAudience
) -> ChallengeAttempt | None:
    """Count one attempt on a live challenge atomically: the challenge's gate.

    Live means of `audience`, not consumed, not expired (database clock)
    and below `max_attempts`; see `documentation/authentication.md#mfa`.

    Returns:
        The challenge, or None if no live challenge of `audience` has this
        token.
    """
    result = await db.execute(
        update(LoginChallenge)
        .where(
            LoginChallenge.token_hash == token_hash,
            LoginChallenge.audience == audience,
            LoginChallenge.consumed_at.is_(None),
            LoginChallenge.expires_at > func.statement_timestamp(),
            LoginChallenge.attempts < max_attempts,
        )
        .values(attempts=LoginChallenge.attempts + 1)
        .returning(
            LoginChallenge.id,
            LoginChallenge.user_id,
            LoginChallenge.password_changed_at,
            LoginChallenge.login_method,
        )
        .execution_options(synchronize_session=False)
    )
    row = result.first()
    return ChallengeAttempt(*row) if row is not None else None


async def consume_challenge(db: AsyncSession, challenge_id: uuid.UUID) -> bool:
    """Mark a challenge used; True if this call consumed it."""
    result = await db.execute(
        update(LoginChallenge)
        .where(LoginChallenge.id == challenge_id, LoginChallenge.consumed_at.is_(None))
        .values(consumed_at=func.now())
        .returning(LoginChallenge.id)
        .execution_options(synchronize_session=False)
    )
    return result.first() is not None


async def delete_ended_login_challenges(db: AsyncSession, limit: int) -> int:
    """Delete up to `limit` expired or consumed challenges; skips locked rows."""
    batch = (
        select(LoginChallenge.id)
        .where(
            or_(
                LoginChallenge.expires_at < func.now(),
                LoginChallenge.consumed_at.is_not(None),
            )
        )
        .limit(limit)
        .with_for_update(skip_locked=True)
    )
    result = await db.execute(
        delete(LoginChallenge)
        .where(LoginChallenge.id.in_(batch.scalar_subquery()))
        .returning(LoginChallenge.id)
        .execution_options(synchronize_session=False)
    )
    return len(result.all())
