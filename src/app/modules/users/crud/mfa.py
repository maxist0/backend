"""MFA methods and recovery codes of a user."""

import uuid
from collections.abc import Collection, Sequence
from datetime import timedelta

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.users.models import MfaMethod, MfaMethodType, MfaRecoveryCode


async def get_confirmed_mfa_methods(
    db: AsyncSession, user_id: uuid.UUID
) -> Sequence[MfaMethod]:
    """Return the user's confirmed MFA methods, oldest first."""
    result = await db.execute(
        select(MfaMethod)
        .where(MfaMethod.user_id == user_id, MfaMethod.confirmed_at.is_not(None))
        .order_by(MfaMethod.confirmed_at)
    )
    return result.scalars().all()


async def has_mfa(db: AsyncSession, user_id: uuid.UUID) -> bool:
    """Tell whether the user has at least one confirmed MFA method."""
    result = await db.execute(
        select(MfaMethod.id)
        .where(MfaMethod.user_id == user_id, MfaMethod.confirmed_at.is_not(None))
        .limit(1)
    )
    return result.first() is not None


async def users_with_mfa(
    db: AsyncSession, user_ids: Collection[uuid.UUID]
) -> set[uuid.UUID]:
    """The users among `user_ids` with at least one confirmed MFA method."""
    if not user_ids:
        return set()
    result = await db.scalars(
        select(MfaMethod.user_id)
        .where(MfaMethod.user_id.in_(user_ids), MfaMethod.confirmed_at.is_not(None))
        .distinct()
    )
    return set(result)


async def get_mfa_method(
    db: AsyncSession, user_id: uuid.UUID, method_type: MfaMethodType
) -> MfaMethod | None:
    """Return the user's MFA method of `method_type`, pending or confirmed, or None."""
    result = await db.execute(
        select(MfaMethod)
        .where(MfaMethod.user_id == user_id, MfaMethod.method == method_type)
        .execution_options(populate_existing=True)
    )
    return result.scalars().first()


async def replace_pending_mfa_method(db: AsyncSession, method: MfaMethod) -> None:
    """Delete the user's pending MFA method of the same type and add `method`.

    The caller holds the user lock and has checked that no confirmed MFA method
    of that type exists.
    """
    await db.execute(
        delete(MfaMethod)
        .where(
            MfaMethod.user_id == method.user_id,
            MfaMethod.method == method.method,
            MfaMethod.confirmed_at.is_(None),
        )
        .execution_options(synchronize_session=False)
    )
    db.add(method)
    await db.flush()


async def confirm_mfa_method(db: AsyncSession, method_id: uuid.UUID, step: int) -> bool:
    """Confirm a pending MFA method with its first code's step; False if not pending."""
    result = await db.execute(
        update(MfaMethod)
        .where(MfaMethod.id == method_id, MfaMethod.confirmed_at.is_(None))
        .values(
            confirmed_at=func.now(),
            last_used_step=step,
            last_used_at=func.now(),
            updated_at=func.now(),
        )
        .returning(MfaMethod.id)
        .execution_options(synchronize_session=False)
    )
    return result.first() is not None


async def accept_totp_step(db: AsyncSession, method_id: uuid.UUID, step: int) -> bool:
    """Record a TOTP code's step unless it or a later one was used: the replay gate.

    Returns:
        True if the step is newer than every accepted one (the code counts),
        False for a replayed or older code, or a method gone or unconfirmed.
    """
    result = await db.execute(
        update(MfaMethod)
        .where(
            MfaMethod.id == method_id,
            MfaMethod.confirmed_at.is_not(None),
            or_(
                MfaMethod.last_used_step.is_(None),
                MfaMethod.last_used_step < step,
            ),
        )
        .values(last_used_step=step, last_used_at=func.now(), updated_at=func.now())
        .returning(MfaMethod.id)
        .execution_options(synchronize_session=False)
    )
    return result.first() is not None


async def delete_mfa_method(db: AsyncSession, method_id: uuid.UUID) -> bool:
    """Delete one MFA method; True if it existed."""
    result = await db.execute(
        delete(MfaMethod)
        .where(MfaMethod.id == method_id)
        .returning(MfaMethod.id)
        .execution_options(synchronize_session=False)
    )
    return result.first() is not None


async def delete_mfa_methods(db: AsyncSession, user_id: uuid.UUID) -> int:
    """Delete every MFA method of the user, pending ones too; count confirmed ones."""
    result = await db.execute(
        delete(MfaMethod)
        .where(MfaMethod.user_id == user_id)
        .returning(MfaMethod.confirmed_at)
        .execution_options(synchronize_session=False)
    )
    return sum(1 for row in result if row[0] is not None)


async def count_unused_recovery_codes(db: AsyncSession, user_id: uuid.UUID) -> int:
    """Return how many recovery codes of the user are still unused."""
    result = await db.execute(
        select(func.count())
        .select_from(MfaRecoveryCode)
        .where(MfaRecoveryCode.user_id == user_id, MfaRecoveryCode.used_at.is_(None))
    )
    return result.scalar_one()


async def replace_recovery_codes(
    db: AsyncSession, user_id: uuid.UUID, code_hashes: Sequence[str]
) -> None:
    """Replace every recovery code of the user by the given hashes."""
    await delete_recovery_codes(db, user_id)
    db.add_all(MfaRecoveryCode(user_id=user_id, code_hash=h) for h in code_hashes)
    await db.flush()


async def delete_recovery_codes(db: AsyncSession, user_id: uuid.UUID) -> None:
    """Delete every recovery code of the user."""
    await db.execute(
        delete(MfaRecoveryCode)
        .where(MfaRecoveryCode.user_id == user_id)
        .execution_options(synchronize_session=False)
    )


async def use_recovery_code(
    db: AsyncSession, user_id: uuid.UUID, code_hash: str
) -> bool:
    """Mark an unused recovery code used, atomically; True if this call used it."""
    result = await db.execute(
        update(MfaRecoveryCode)
        .where(
            MfaRecoveryCode.user_id == user_id,
            MfaRecoveryCode.code_hash == code_hash,
            MfaRecoveryCode.used_at.is_(None),
        )
        .values(used_at=func.now())
        .returning(MfaRecoveryCode.id)
        .execution_options(synchronize_session=False)
    )
    return result.first() is not None


async def delete_stale_pending_mfa_methods(
    db: AsyncSession, older_than: timedelta, limit: int
) -> int:
    """Delete up to `limit` enrollments never confirmed within `older_than`.

    Skips locked rows; see `documentation/authentication.md#cleanup`.
    """
    batch = (
        select(MfaMethod.id)
        .where(
            MfaMethod.confirmed_at.is_(None),
            MfaMethod.created_at < func.now() - older_than,
        )
        .order_by(MfaMethod.created_at)
        .limit(limit)
        .with_for_update(skip_locked=True)
    )
    result = await db.execute(
        delete(MfaMethod)
        .where(MfaMethod.id.in_(batch.scalar_subquery()))
        .returning(MfaMethod.id)
        .execution_options(synchronize_session=False)
    )
    return len(result.all())
