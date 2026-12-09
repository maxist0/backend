"""Email tokens: verification, password reset and email change."""

import uuid
from datetime import timedelta
from typing import NamedTuple

from sqlalchemy import ColumnElement, and_, delete, func, not_, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import utcnow
from app.modules.auth.models import EmailToken, EmailTokenPurpose
from app.modules.users import User


async def create_email_token(db: AsyncSession, token: EmailToken) -> EmailToken:
    """Add an email token to the session."""
    db.add(token)
    return token


def _created_after_password_change() -> ColumnElement[bool]:
    """Email-token condition: created after the owner's last password change.

    A token created before it (or at the same instant) is dead, also when
    the change did not see it to invalidate it. A plain sub-select on
    `users`: it takes no lock there, so the lock order is unchanged.
    """
    return not_(
        select(User.id)
        .where(
            User.id == EmailToken.user_id,
            User.password_changed_at >= EmailToken.created_at,
        )
        .exists()
    )


class EmailTokenState(NamedTuple):
    """The state of an email token, read without locking.

    `closed`: invalidated, or created before the owner's last password
    change. `expired` uses the database clock, like the redemption.
    """

    user_id: uuid.UUID
    purpose: EmailTokenPurpose
    used: bool
    expired: bool
    closed: bool

    def is_open(self) -> bool:
        """Whether the redemption would accept the token now."""
        return not (self.used or self.expired or self.closed)


async def get_email_token_state(
    db: AsyncSession, token_hash: str
) -> EmailTokenState | None:
    """Return the state of the email token with this hash, or None.

    Informational only: the redemption (`consume_email_token`) decides,
    and this read names a refusal or saves a redemption's cost. A plain
    `SELECT`: no lock, so the lock order is unchanged.
    """
    result = await db.execute(
        select(
            EmailToken.user_id,
            EmailToken.purpose,
            EmailToken.used_at.is_not(None),
            EmailToken.expires_at <= func.now(),
            or_(
                EmailToken.invalidated_at.is_not(None),
                not_(_created_after_password_change()),
            ),
        )
        .where(EmailToken.token_hash == token_hash)
        .order_by(EmailToken.created_at.desc())
        .limit(1)
    )
    row = result.first()
    if row is None:
        return None
    user_id, purpose, used, expired, closed = row
    return EmailTokenState(user_id, purpose, bool(used), bool(expired), bool(closed))


async def lock_open_email_token(
    db: AsyncSession, token_id: uuid.UUID
) -> EmailToken | None:
    """Lock and return an email token if it is still open.

    Open means not used, not invalidated, not expired and created after
    the owner's last password change. The row lock
    (`FOR NO KEY UPDATE`, held until the transaction ends) makes a
    redemption or an invalidation of this token wait, so it sees the hash
    the caller sets; a token that a committed change closed meanwhile is
    not returned. `email_tokens` is first in the lock order.
    """
    result = await db.execute(
        select(EmailToken)
        .where(
            EmailToken.id == token_id,
            EmailToken.used_at.is_(None),
            EmailToken.invalidated_at.is_(None),
            EmailToken.expires_at > func.now(),
            _created_after_password_change(),
        )
        .with_for_update(key_share=True, of=EmailToken)
    )
    return result.scalars().first()


async def set_email_token_hash(
    db: AsyncSession, token_id: uuid.UUID, token_hash: str
) -> None:
    """Replace the stored hash of an email token."""
    await db.execute(
        update(EmailToken)
        .where(EmailToken.id == token_id)
        .values(token_hash=token_hash)
        .execution_options(synchronize_session=False)
    )


async def invalidate_email_token(db: AsyncSession, token_id: uuid.UUID) -> None:
    """Soft-invalidate one email token."""
    await db.execute(
        update(EmailToken)
        .where(EmailToken.id == token_id, EmailToken.invalidated_at.is_(None))
        .values(invalidated_at=utcnow())
        .execution_options(synchronize_session=False)
    )


async def consume_email_token(
    db: AsyncSession, token_hash: str, *purposes: EmailTokenPurpose
) -> tuple[uuid.UUID, uuid.UUID, EmailTokenPurpose, str | None] | None:
    """Atomically redeem a single-use email token of one of `purposes`.

    `UPDATE ... SET used_at = now() WHERE <still valid> RETURNING`: of
    several concurrent redemptions exactly one gets a row. Returns
    `(token_id, user_id, purpose, new_email)` or None if the token is
    unknown, used, invalidated, expired, of another purpose, or created
    before the owner's last password change. Such a token is refused, not
    marked: the condition cannot become true again.

    The caller commits it together with the effect of the token, so a
    failure before that rolls the redemption back.
    """
    result = await db.execute(
        update(EmailToken)
        .where(
            EmailToken.token_hash == token_hash,
            EmailToken.purpose.in_(purposes),
            EmailToken.used_at.is_(None),
            EmailToken.invalidated_at.is_(None),
            EmailToken.expires_at > func.now(),
            _created_after_password_change(),
        )
        .values(used_at=func.now())
        .returning(
            EmailToken.id, EmailToken.user_id, EmailToken.purpose, EmailToken.new_email
        )
    )
    row = result.first()
    if row is None:
        return None
    return row[0], row[1], row[2], row[3]


async def set_email_token_previous_email(
    db: AsyncSession, token_id: uuid.UUID, previous_email: str
) -> None:
    """Store the address an email change replaces."""
    await db.execute(
        update(EmailToken)
        .where(EmailToken.id == token_id)
        .values(previous_email=previous_email)
        .execution_options(synchronize_session=False)
    )


async def get_email_token(db: AsyncSession, token_id: uuid.UUID) -> EmailToken | None:
    """Return an email token in any state, without locking it."""
    result = await db.execute(select(EmailToken).where(EmailToken.id == token_id))
    return result.scalars().first()


async def invalidate_tokens_for_user_purpose(
    db: AsyncSession,
    user_id: uuid.UUID,
    purpose: EmailTokenPurpose,
) -> None:
    """Soft-invalidate the user's open tokens of `purpose`."""
    await db.execute(
        update(EmailToken)
        .where(
            and_(
                EmailToken.user_id == user_id,
                EmailToken.purpose == purpose,
                EmailToken.used_at.is_(None),
                EmailToken.invalidated_at.is_(None),
            )
        )
        .values(invalidated_at=utcnow())
    )


async def invalidate_open_email_tokens(db: AsyncSession, user_id: uuid.UUID) -> None:
    """Soft-invalidate every open email token of the user, of any purpose.

    Ends a pending verification, email change and password reset at once.
    `email_tokens` comes first in the lock order, so call this before the
    user lock.
    """
    await db.execute(
        update(EmailToken)
        .where(
            EmailToken.user_id == user_id,
            EmailToken.used_at.is_(None),
            EmailToken.invalidated_at.is_(None),
        )
        .values(invalidated_at=utcnow())
    )


# PostgreSQL's GREATEST ignores NULL arguments, so these are the latest of
# the row's timestamps: when it (or its family) ended, or a later
# revocation, use or invalidation. The first argument is NOT NULL, so the
# value is never NULL. The extra `... < cutoff` on the first argument is
# implied by it, but lets the planner use that column's index, oldest rows
# first.


async def delete_closed_email_tokens(
    db: AsyncSession, retention: timedelta, limit: int
) -> int:
    """Delete up to `limit` email tokens closed longer than `retention` ago.

    Closed means expired, and also last changed (used or invalidated)
    before the cutoff. Every token expires within a day of its request, so
    this removes used, invalidated and never redeemed tokens alike, together
    with their `new_email` and `previous_email`. Rows locked by another
    transaction are skipped (`SKIP LOCKED`).

    Returns:
        The number of deleted tokens.
    """
    cutoff = func.now() - retention
    batch = (
        select(EmailToken.id)
        .where(
            EmailToken.expires_at < cutoff,
            func.greatest(
                EmailToken.expires_at, EmailToken.used_at, EmailToken.invalidated_at
            )
            < cutoff,
        )
        .order_by(EmailToken.expires_at)
        .limit(limit)
        .with_for_update(skip_locked=True)
    )
    result = await db.execute(
        delete(EmailToken)
        .where(EmailToken.id.in_(batch.scalar_subquery()))
        .returning(EmailToken.id)
        .execution_options(synchronize_session=False)
    )
    return len(result.all())
