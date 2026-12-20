"""The admin API's views of accounts: the list, the detail, the sessions.

Every answer about one account carries `manage_block` for the calling
admin; the actions themselves are in `admin_actions.py`. See
`documentation/authentication.md#admin-user-management`.
"""

import uuid
from typing import Protocol

from sqlalchemy.ext.asyncio import AsyncSession

from app.core import CountedPage, Page, Pagination, SortedPageParams, platform_roles
from app.modules.users import crud
from app.modules.users.errors import UserNotFoundError
from app.modules.users.models import User, lock_is_active
from app.modules.users.schemas import (
    AdminMfaMethodResponse,
    AdminSessionResponse,
    AdminUserFilters,
    AdminUserListItem,
    AdminUserResponse,
)
from app.modules.users.service.admin_actions import manage_block


class AdminAction(Protocol):
    """An action of `admin_actions.py` that answers with the account's state."""

    async def __call__(
        self,
        db: AsyncSession,
        user_id: uuid.UUID,
        /,
        *,
        ip_address: str | None = None,
        actor_id: uuid.UUID | None = None,
    ) -> bool:
        """Change the account; False if it does not exist or nothing changed."""
        ...


def _list_item(user: User, *, has_mfa: bool, roles: list[str]) -> AdminUserListItem:
    return AdminUserListItem(
        id=user.id,
        username=user.username,
        email=user.email,
        display_name=user.display_name,
        is_active=user.is_active,
        is_locked=lock_is_active(user.is_locked, user.locked_until),
        is_email_verified=user.is_email_verified,
        password_change_required=user.password_change_required,
        has_mfa=has_mfa,
        platform_roles=roles,
        created_at=user.created_at,
        last_login_at=user.last_login_at,
    )


async def list_users_for_admin(
    db: AsyncSession, page: SortedPageParams, filters: AdminUserFilters
) -> CountedPage[AdminUserListItem]:
    """One page of accounts for the admin list in the requested sort.

    Args:
        db: The request's session; only reads.
        page: The route's pagination and sort (default: newest first).
        filters: The route's filters, checked already; each one given
            narrows the list.

    Returns:
        The page with `total`, the number of matching accounts.
    """
    found = await crud.list_users(db, page, filters)
    users = found.rows
    ids = [user.id for user in users]
    with_mfa = await crud.users_with_mfa(db, ids)
    roles = await crud.current_platform_roles(db, ids)
    return CountedPage(
        items=[
            _list_item(user, has_mfa=user.id in with_mfa, roles=roles.get(user.id, []))
            for user in users
        ],
        next_cursor=found.next_cursor,
        total=found.total or 0,
    )


async def get_user_for_admin(
    db: AsyncSession, actor_id: uuid.UUID, user_id: uuid.UUID
) -> AdminUserResponse:
    """The admin detail of one account.

    Args:
        db: The request's session; only reads.
        actor_id: The calling admin, for `manage_block`.
        user_id: The account.

    Returns:
        The detail.

    Raises:
        UserNotFoundError: No such user.
    """
    user = await crud.get_user_by_id(db, user_id)
    if user is None:
        raise UserNotFoundError
    methods = await crud.get_confirmed_mfa_methods(db, user_id)
    roles = sorted(role.value for role in await platform_roles(db, user_id))
    item = _list_item(user, has_mfa=bool(methods), roles=roles)
    return AdminUserResponse(
        **item.model_dump(),
        locked_until=user.locked_until,
        failed_login_attempts=user.failed_login_attempts,
        mfa_methods=[
            AdminMfaMethodResponse(
                id=method.id,
                type=method.method,
                created_at=method.created_at,
                last_used_at=method.last_used_at,
            )
            for method in methods
        ],
        recovery_codes_remaining=await crud.count_unused_recovery_codes(db, user_id),
        updated_at=user.updated_at,
        manage_block=await manage_block(db, actor_id, user_id),
    )


async def run_admin_action(
    db: AsyncSession,
    action: AdminAction,
    user_id: uuid.UUID,
    *,
    actor_id: uuid.UUID,
    ip_address: str | None,
) -> AdminUserResponse:
    """Run one action of `admin_actions.py` and answer with the account's state.

    A no-op (the account is in that state already) answers the same way.

    Raises:
        UserNotFoundError: No such user.
        OwnAccountError: The admin's own account.
        PlatformAccountProtectedError: The account is protected.
    """
    await action(db, user_id, ip_address=ip_address, actor_id=actor_id)
    return await get_user_for_admin(db, actor_id, user_id)


async def list_user_sessions_for_admin(
    db: AsyncSession,
    user_id: uuid.UUID,
    current_family: uuid.UUID,
    page: Pagination,
) -> Page[AdminSessionResponse]:
    """One page of an account's live sessions, public and admin, newest first.

    Args:
        db: The request's session; only reads.
        user_id: The account.
        current_family: The calling admin's session (`sid`), for `current`.
        page: The route's pagination.

    Returns:
        The page; `id` is the session family, as in `GET /users/me/sessions`.

    Raises:
        UserNotFoundError: No such user.
    """
    if await crud.get_user_by_id(db, user_id) is None:
        raise UserNotFoundError
    rows, next_cursor = await crud.list_active_session_families(db, user_id, page, None)
    signed_in = await crud.get_family_sign_in_times(
        db, user_id, [row.family_id for row in rows]
    )
    return Page(
        items=[
            AdminSessionResponse(
                id=row.family_id,
                signed_in_at=signed_in[row.family_id],
                last_active_at=row.created_at,
                expires_at=row.family_expires_at,
                ip_address=row.ip_address,
                user_agent=row.user_agent,
                device_name=row.device_name,
                amr=list(row.amr),
                current=row.family_id == current_family,
                audience=row.audience,
            )
            for row in rows
        ],
        next_cursor=next_cursor,
    )
