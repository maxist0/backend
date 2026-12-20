"""Admin route `GET ""`: the account list with search and filters.

Its path is empty, and FastAPI refuses to include a router whose prefix and
route path are both empty, so this file's `router` is the base of the users
admin router (`router/__init__.py`), which `create_app()` mounts under
`<API_PREFIX>/admin/users`.
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Query, status
from fastapi.exceptions import RequestValidationError
from pydantic import AwareDatetime

from app.core import (
    CountedPage,
    DbSession,
    PlatformRole,
    SortedPageParams,
    problem_responses,
    sorted_pagination,
)
from app.modules.users import service
from app.modules.users.errors import UserNotFoundError
from app.modules.users.router._shared import READ_DEPENDENCIES, READ_ERRORS
from app.modules.users.schemas import (
    ADMIN_USER_SORT_FIELDS,
    AdminUserFilters,
    AdminUserListItem,
    AdminUserStatus,
    admin_user_filter_errors,
)

router = APIRouter(tags=["admin: users"])

# `limit` (up to 200: the admin table offers pages of 25 to 200), `cursor`
# and `sort` over the sortable fields.
UserPagination = Annotated[
    SortedPageParams,
    Depends(sorted_pagination(*ADMIN_USER_SORT_FIELDS, max_page_size=200)),
]
_LIST_ERRORS = tuple(error for error in READ_ERRORS if error is not UserNotFoundError)


def _user_filters(  # noqa: PLR0913 - one parameter per query parameter
    *,
    q: Annotated[
        str | None,
        Query(
            min_length=1,
            max_length=100,
            description="A case-insensitive part of the username, email or name.",
        ),
    ] = None,
    statuses: Annotated[
        list[AdminUserStatus] | None,
        Query(
            alias="status",
            max_length=len(AdminUserStatus),
            description="Repeatable; accounts in any of these states.",
        ),
    ] = None,
    mfa: Annotated[
        bool | None, Query(description="With or without a confirmed MFA method.")
    ] = None,
    platform_role: Annotated[
        bool | None, Query(description="Holds any platform role now, or none.")
    ] = None,
    roles: Annotated[
        list[PlatformRole] | None,
        Query(
            alias="role",
            max_length=len(PlatformRole),
            description="Repeatable; holds any of these platform roles now.",
        ),
    ] = None,
    created_from: Annotated[
        AwareDatetime | None,
        Query(description="Created at or after; RFC 3339 with an offset."),
    ] = None,
    created_to: Annotated[
        AwareDatetime | None,
        Query(description="Created before; RFC 3339 with an offset."),
    ] = None,
    last_login_from: Annotated[
        AwareDatetime | None,
        Query(description="Last signed in at or after; RFC 3339 with an offset."),
    ] = None,
    last_login_to: Annotated[
        AwareDatetime | None,
        Query(description="Last signed in before; RFC 3339 with an offset."),
    ] = None,
    never_logged_in: Annotated[
        bool | None, Query(description="Has never signed in, or has.")
    ] = None,
) -> AdminUserFilters:
    """The list's filters from the query; contradictions are a 422.

    Raises:
        RequestValidationError: An empty range or `never_logged_in=true`
            with a last-login bound; a 422 at the parameter named.
    """
    filters = AdminUserFilters(
        q=q,
        statuses=frozenset(statuses or ()),
        mfa=mfa,
        platform_role=platform_role,
        roles=frozenset(roles or ()),
        created_from=created_from,
        created_to=created_to,
        last_login_from=last_login_from,
        last_login_to=last_login_to,
        never_logged_in=never_logged_in,
    )
    errors = admin_user_filter_errors(filters)
    if errors:
        raise RequestValidationError(
            [
                {"type": "value_error", "loc": ("query", field), "msg": message}
                for field, message in errors
            ]
        )
    return filters


@router.get(
    "",
    status_code=status.HTTP_200_OK,
    summary="List accounts",
    dependencies=READ_DEPENDENCIES,
    responses=problem_responses(*_LIST_ERRORS),
)
async def list_users(
    *,
    db: DbSession,
    page: UserPagination,
    filters: Annotated[AdminUserFilters, Depends(_user_filters)],
) -> CountedPage[AdminUserListItem]:
    """List accounts with cursor pagination, newest first unless sorted.

    Every filter given narrows the list. `q` finds a case-insensitive part
    of the username, the email address or the display name (`%` and `_`
    count as plain characters). `status` (repeatable, any of them):
    `active` (active and not locked), `deactivated`, `locked` (the admin
    lock or a running timed lock), `unverified`, `password_change_required`.
    `mfa` and `platform_role` (a role held now) filter by true or false;
    `role` (repeatable, any of them) by the platform roles held now.
    `created_from`/`created_to` and `last_login_from`/`last_login_to` are
    RFC 3339 times with an offset, `from` inclusive and `to` exclusive; a
    last-login bound never matches an account that has not signed in, and
    `never_logged_in` selects those (true) or the others (false). An empty
    range, or `never_logged_in=true` with a last-login bound, is a 422.
    `sort`: up to 3 keys `field:asc|desc` over `username`, `email`,
    `display_name`, `created_at`, `last_login_at` (empty values last, text
    without case). A cursor carries the sort but not the filters: with
    other filters it continues after the same position. `total` counts the
    matches. Needs `users:user.read`.
    """
    return await service.list_users_for_admin(db, page, filters)
