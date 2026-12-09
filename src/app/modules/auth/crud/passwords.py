"""Password credentials and the password-change markers on `users`."""

import uuid
from datetime import datetime

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import utcnow
from app.modules.auth.models import PasswordCredential
from app.modules.users import User


async def create_password_credential(
    db: AsyncSession, credential: PasswordCredential
) -> PasswordCredential:
    """Add a password credential to the session."""
    db.add(credential)
    return credential


async def get_password_version(
    db: AsyncSession, user_id: uuid.UUID
) -> tuple[str, datetime | None] | None:
    """Return `(password_hash, users.password_changed_at)` in one statement.

    One statement reads both from one snapshot, so the version always
    belongs to the hash. None if the user has no password credential.
    """
    result = await db.execute(
        select(PasswordCredential.password_hash, User.password_changed_at)
        .join(User, User.id == PasswordCredential.user_id)
        .where(PasswordCredential.user_id == user_id)
    )
    row = result.first()
    if row is None:
        return None
    return row[0], row[1]


async def update_password_hash(
    db: AsyncSession,
    user_id: uuid.UUID,
    new_hash: str,
    *,
    expected_hash: str | None = None,
) -> bool:
    """Replace the user's password hash.

    With `expected_hash` only that hash is replaced, so a rehash never
    overwrites a password changed meanwhile. Returns True if a row changed.
    """
    conditions = [PasswordCredential.user_id == user_id]
    if expected_hash is not None:
        conditions.append(PasswordCredential.password_hash == expected_hash)
    result = await db.execute(
        update(PasswordCredential)
        .where(*conditions)
        .values(password_hash=new_hash, updated_at=utcnow())
        .returning(PasswordCredential.id)
    )
    return result.first() is not None


async def mark_password_changed(db: AsyncSession, user_id: uuid.UUID) -> None:
    """Set `users.password_changed_at` to now: a new credential version.

    The application clock, like the `iat` of the access tokens it is
    compared with (`User.password_changed_after`). Clears a forced password
    change: the password has changed.
    """
    await db.execute(
        update(User)
        .where(User.id == user_id)
        .values(
            password_changed_at=utcnow(),
            password_change_required=False,
            updated_at=func.now(),
        )
        .execution_options(synchronize_session=False)
    )


async def mark_password_changed_if_unchanged(
    db: AsyncSession, user_id: uuid.UUID, seen: datetime | None
) -> bool:
    """`mark_password_changed`, only if the version is still `seen`.

    Returns False, and changes nothing, if a password change or reset was
    committed since `seen` was read.
    """
    result = await db.execute(
        update(User)
        .where(
            User.id == user_id,
            User.password_changed_at.is_not_distinct_from(seen),
        )
        .values(
            password_changed_at=utcnow(),
            password_change_required=False,
            updated_at=func.now(),
        )
        .returning(User.id)
        .execution_options(synchronize_session=False)
    )
    return result.first() is not None


async def require_password_change(db: AsyncSession, user_id: uuid.UUID) -> bool:
    """Set `users.password_change_required` for a forced password change.

    Only for a user with a password credential: without one, no change
    could ever clear the flag. The credential is read in a sub-select, which
    locks nothing there. Returns False (nothing changed) without one.
    """
    has_password = (
        select(PasswordCredential.id)
        .where(PasswordCredential.user_id == User.id)
        .exists()
    )
    result = await db.execute(
        update(User)
        .where(User.id == user_id, has_password)
        .values(password_change_required=True, updated_at=func.now())
        .returning(User.id)
        .execution_options(synchronize_session=False)
    )
    return result.first() is not None
