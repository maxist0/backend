"""Admin route `GET ""`: the organization list with a name search.

Its path is empty, and FastAPI refuses to include a router whose prefix and
route path are both empty, so this file's `router` is the base of the
organizations admin router (`router/__init__.py`), which `create_app()`
mounts under `<API_PREFIX>/admin/organizations`.
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Query, status

from app.core import (
    CountedPage,
    DbSession,
    SortedPageParams,
    problem_responses,
    sorted_pagination,
)
from app.modules.organizations import service
from app.modules.organizations.models import NAME_MAX_LENGTH
from app.modules.organizations.router._shared import (
    ADMIN_READ_DEPENDENCIES,
    ADMIN_READ_ERRORS,
)
from app.modules.organizations.schemas import (
    ADMIN_ORGANIZATION_SORT_FIELDS,
    OrganizationResponse,
)

router = APIRouter(tags=["admin: organizations"])

OrganizationPagination = Annotated[
    SortedPageParams,
    Depends(sorted_pagination(*ADMIN_ORGANIZATION_SORT_FIELDS, max_page_size=200)),
]


@router.get(
    "",
    status_code=status.HTTP_200_OK,
    summary="List organizations",
    dependencies=ADMIN_READ_DEPENDENCIES,
    responses=problem_responses(*ADMIN_READ_ERRORS),
)
async def list_organizations(
    *,
    db: DbSession,
    page: OrganizationPagination,
    q: Annotated[
        str | None,
        Query(
            min_length=1,
            max_length=NAME_MAX_LENGTH,
            description="A case-insensitive part of the name.",
        ),
    ] = None,
) -> CountedPage[OrganizationResponse]:
    """List every organization with cursor pagination, newest first unless sorted.

    `q` finds a case-insensitive part of the name (`%` and `_` count as
    plain characters). `sort`: up to 3 keys `field:asc|desc` over `name`
    (without case) and `created_at`. A cursor carries the sort but not `q`.
    `total` counts the matches. Needs `organizations:organization.read`.
    """
    return await service.list_organizations_for_admin(db, page, q)
