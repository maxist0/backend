"""Password credentials and the password-change markers on `users`."""

import uuid
from datetime import datetime
from typing import NamedTuple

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


class StoredPassword(NamedTuple):
    """A password hash and the credential version read with it."""

    password_hash: str
    # `users.password_changed_at`; None: never changed.
    changed_at: datetime | None


async def get_password_version(
    db: AsyncSession, user_id: uuid.UUID
) -> StoredPassword | None:
    """Read the hash and its version in one statement; None without a credential.

    One snapshot, so the version always belongs to the hash.
    """
    result = await db.execute(
        select(PasswordCredential.password_hash, User.password_changed_at)
        .join(User, User.id == PasswordCredential.user_id)
        .where(PasswordCredential.user_id == user_id)
    )
    row = result.first()
    if row is None:
        return None
    return StoredPassword(row[0], row[1])


async def update_password_hash(
    db: AsyncSession,
    user_id: uuid.UUID,
    new_hash: str,
    *,
    expected_hash: str | None = None,
) -> bool:
    """Replace the user's password hash; True if a row changed.

    With `expected_hash` only that hash is replaced, so a rehash never
    overwrites a password changed meanwhile.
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
    """Set a new credential version and clear a forced password change.

    The application clock, like the access tokens' `iat` it is compared with.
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
    """`mark_password_changed` if the version is still `seen`; False otherwise."""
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
    """Set `users.password_change_required`; False without a password credential.

    Without a credential no change could ever clear the flag. The sub-select
    on the credential locks nothing.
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
