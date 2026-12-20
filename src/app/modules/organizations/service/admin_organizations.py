"""The admin's lookup of organizations: the list with a name search, and one.

`organizations` has no row-level security (it is the cross-organization
index), so these reads need no binding. See
documentation/organizations.md#the-admin-lookup.
"""

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.core import CountedPage, SortedPageParams
from app.modules.organizations import crud
from app.modules.organizations.errors import OrganizationNotFoundError
from app.modules.organizations.models import Organization
from app.modules.organizations.schemas import OrganizationResponse


def _item(org: Organization) -> OrganizationResponse:
    return OrganizationResponse(
        id=org.id, name=org.name, created_at=org.created_at, updated_at=org.updated_at
    )


async def list_organizations_for_admin(
    db: AsyncSession, page: SortedPageParams, q: str | None
) -> CountedPage[OrganizationResponse]:
    """One page of organizations for the admin in the requested sort.

    Args:
        db: The request's session; only reads.
        page: The route's pagination and sort (default: newest first).
        q: A case-insensitive part of the name; None for all.

    Returns:
        The page with `total`, the number of matching organizations.
    """
    found = await crud.list_organizations_for_admin(db, page, q)
    return CountedPage(
        items=[_item(org) for org in found.rows],
        next_cursor=found.next_cursor,
        total=found.total or 0,
    )


async def get_organization_for_admin(
    db: AsyncSession, org_id: uuid.UUID
) -> OrganizationResponse:
    """One organization for the admin, member or not.

    Raises:
        OrganizationNotFoundError: No organization has this id.
    """
    org = await crud.get_organization(db, org_id)
    if org is None:
        raise OrganizationNotFoundError
    return _item(org)
