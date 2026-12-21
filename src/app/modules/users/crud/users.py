"""Queries on `users`; no function commits or rolls back."""

import uuid
from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import ColumnElement, and_, func, not_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute

from app.core import (
    PageRows,
    PlatformRole,
    PlatformRoleAssignment,
    SortColumn,
    SortedPageParams,
    paginate_sorted,
    utcnow,
)
from app.modules.users.crud.platform_roles import held_now
from app.modules.users.models import MfaMethod, User
from app.modules.users.schemas import AdminUserFilters, AdminUserStatus


async def get_user_by_id(db: AsyncSession, user_id: uuid.UUID) -> User | None:
    """Return the user with this id, or None."""
    result = await db.execute(select(User).where(User.id == user_id))
    return result.scalars().first()


async def get_user_names(
    db: AsyncSession, user_ids: Sequence[uuid.UUID]
) -> list[tuple[uuid.UUID, str, str | None, str]]:
    """Id, username, display name and email of each existing user among `user_ids`."""
    if not user_ids:
        return []
    rows = await db.execute(
        select(User.id, User.username, User.display_name, User.email).where(
            User.id.in_(user_ids)
        )
    )
    return [
        (user_id, username, display, email)
        for user_id, username, display, email in rows
    ]


async def get_user_by_username(db: AsyncSession, username: str) -> User | None:
    """Return the user with this username in any casing, or None.

    Filters on `lower(username)`, the expression of the unique index.
    """
    result = await db.execute(
        select(User).where(func.lower(User.username) == func.lower(username))
    )
    return result.scalars().first()


async def get_user_by_email(db: AsyncSession, email: str) -> User | None:
    """Return the user with this email address (stored lower case), or None."""
    result = await db.execute(select(User).where(User.email == email))
    return result.scalars().first()


async def create_user(db: AsyncSession, user: User) -> User:
    """Insert `user` and flush, so a unique violation is raised here."""
    db.add(user)
    await db.flush()
    return user


async def update_user(db: AsyncSession, user: User) -> User:
    """Stamp `updated_at` on `user` and flush, so a unique violation is raised here."""
    user.updated_at = utcnow()
    db.add(user)
    await db.flush()
    return user


# The escape character of the admin search's LIKE patterns.
_ESCAPE = "!"


def _contains(
    column: InstrumentedAttribute[str] | InstrumentedAttribute[str | None], text: str
) -> ColumnElement[bool]:
    """`lower(column)` contains `text`, with LIKE's wildcards taken literally."""
    escaped = (
        text.lower()
        .replace(_ESCAPE, _ESCAPE * 2)
        .replace("%", f"{_ESCAPE}%")
        .replace("_", f"{_ESCAPE}_")
    )
    return func.lower(column).like(f"%{escaped}%", escape=_ESCAPE)


def _status_filter(status: AdminUserStatus) -> ColumnElement[bool]:
    lock_active = and_(
        User.is_locked.is_(True),
        or_(User.locked_until.is_(None), User.locked_until > func.now()),
    )
    match status:
        case AdminUserStatus.ACTIVE:
            return and_(User.is_active.is_(True), not_(lock_active))
        case AdminUserStatus.DEACTIVATED:
            return User.is_active.is_(False)
        case AdminUserStatus.LOCKED:
            return lock_active
        case AdminUserStatus.UNVERIFIED:
            return User.is_email_verified.is_(False)
        case AdminUserStatus.PASSWORD_CHANGE_REQUIRED:
            return User.password_change_required.is_(True)


def _holds_role(roles: Sequence[PlatformRole] = ()) -> ColumnElement[bool]:
    """The user holds a platform role now; with `roles`, one of them."""
    held = select(PlatformRoleAssignment.id).where(
        PlatformRoleAssignment.user_id == User.id, held_now()
    )
    if roles:
        held = held.where(PlatformRoleAssignment.role.in_(roles))
    return held.exists()


def _range(
    column: InstrumentedAttribute[datetime] | InstrumentedAttribute[datetime | None],
    start: datetime | None,
    end: datetime | None,
) -> list[ColumnElement[bool]]:
    """`start <= column < end` for the bounds given; NULL never matches one."""
    bounds: list[ColumnElement[bool]] = []
    if start is not None:
        bounds.append(column >= start)
    if end is not None:
        bounds.append(column < end)
    return bounds


# The sortable fields of the admin list (`ADMIN_USER_SORT_FIELDS`; a unit test
# keeps both equal). Text sorts ignore case like the
# search; the email address is stored in lower case already.
ADMIN_USER_SORT_COLUMNS: dict[str, SortColumn] = {
    "username": SortColumn(User.username, case_insensitive=True),
    "email": SortColumn(User.email),
    "display_name": SortColumn(User.display_name, case_insensitive=True),
    "created_at": SortColumn(User.created_at),
    "last_login_at": SortColumn(User.last_login_at),
}


async def list_users(
    db: AsyncSession, page: SortedPageParams, filters: AdminUserFilters
) -> PageRows[User]:
    """One page of users for the admin list in the requested sort, and the count.

    Every filter given narrows the list (AND); the values of `statuses` and
    of `roles` widen it among themselves (OR). `q` is a case-insensitive
    substring of the username, the email address or the display name; a
    sequential scan, see README known issues. A bound on the last login
    never matches an account that has not signed in.
    """
    statement = select(User)
    q = filters.q
    if q:
        statement = statement.where(
            or_(
                _contains(User.username, q),
                _contains(User.email, q),
                _contains(User.display_name, q),
            )
        )
    if filters.statuses:
        statement = statement.where(
            or_(*(_status_filter(status) for status in sorted(filters.statuses)))
        )
    if filters.mfa is not None:
        has_mfa = (
            select(MfaMethod.id)
            .where(MfaMethod.user_id == User.id, MfaMethod.confirmed_at.is_not(None))
            .exists()
        )
        statement = statement.where(has_mfa if filters.mfa else not_(has_mfa))
    if filters.platform_role is not None:
        holds = _holds_role()
        statement = statement.where(holds if filters.platform_role else not_(holds))
    if filters.roles:
        statement = statement.where(_holds_role(sorted(filters.roles)))
    statement = statement.where(
        *_range(User.created_at, filters.created_from, filters.created_to),
        *_range(User.last_login_at, filters.last_login_from, filters.last_login_to),
    )
    if filters.never_logged_in is not None:
        never = User.last_login_at.is_(None)
        statement = statement.where(never if filters.never_logged_in else not_(never))
    return await paginate_sorted(
        db,
        statement,
        key=User.id,
        page=page,
        columns=ADMIN_USER_SORT_COLUMNS,
        count=True,
    )
