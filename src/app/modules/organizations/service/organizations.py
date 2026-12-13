"""Founding, listing and renaming organizations."""

import uuid

from sqlalchemy.dialects.postgresql import Range
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import OrgRole, Page, Pagination, bind_org, database_now, get_logger
from app.modules.organizations import crud
from app.modules.organizations.errors import OrganizationNotFoundError
from app.modules.organizations.models import (
    Membership,
    Organization,
    OrganizationRole,
    OrgRoleAssignment,
    PrincipalType,
)
from app.modules.organizations.schemas import (
    MyOrganizationResponse,
    OrganizationResponse,
)
from app.modules.organizations.service._shared import AuditEventType, audit

logger = get_logger(__name__)

# Names of the default role rows; the frontend translates by `key`.
_DEFAULT_ROLE_NAMES = {
    OrgRole.OWNER: "Owner",
    OrgRole.ADMIN: "Admin",
    OrgRole.MEMBER: "Member",
    OrgRole.GUEST: "Guest",
}


async def create_organization(
    db: AsyncSession, user_id: uuid.UUID, name: str, ip_address: str | None
) -> OrganizationResponse:
    """Found an organization; the caller becomes a member and its owner.

    Args:
        db: The request's session; committed here.
        user_id: The founder.
        name: The organization's name.
        ip_address: Client IP, for the audit event.

    Returns:
        The new organization.
    """
    now = await database_now(db)
    organization = Organization(name=name, created_by=user_id)
    await crud.add_rows(db, organization)
    membership = Membership(
        org_id=organization.id,
        user_id=user_id,
        valid=Range(now, None, bounds="[)"),
    )
    roles = [
        OrganizationRole(org_id=organization.id, builtin_key=key, name=label)
        for key, label in _DEFAULT_ROLE_NAMES.items()
    ]
    await crud.add_rows(db, membership)
    # The role tables are isolated by row-level security on the organization.
    await bind_org(db, organization.id)
    await crud.add_rows(db, *roles)
    owner_role = next(role for role in roles if role.builtin_key is OrgRole.OWNER)
    await crud.add_rows(
        db,
        OrgRoleAssignment(
            org_id=organization.id,
            role_id=owner_role.id,
            principal_type=PrincipalType.USER,
            principal_id=user_id,
            valid=Range(now, None, bounds="[)"),
            granted_by=user_id,
        ),
    )
    await audit(
        db,
        AuditEventType.ORGANIZATION_CREATED,
        actor_id=user_id,
        org_id=organization.id,
        ip_address=ip_address,
    )
    response = _response(organization)
    await db.commit()
    logger.info(
        "organizations.created", org_id=str(organization.id), user_id=str(user_id)
    )
    return response


async def list_my_organizations(
    db: AsyncSession, user_id: uuid.UUID, page: Pagination
) -> Page[MyOrganizationResponse]:
    """One page of the organizations the user is an active member of.

    Args:
        db: The request's session.
        user_id: The signed-in user.
        page: The route's pagination.

    Returns:
        The page, newest membership first.
    """
    memberships, next_cursor = await crud.list_my_memberships(db, user_id, page)
    organizations = await crud.get_organizations(
        db, {membership.org_id for membership in memberships}
    )
    return Page(
        items=[
            MyOrganizationResponse(
                id=membership.org_id,
                name=organizations[membership.org_id].name,
                joined_at=membership.valid.lower or membership.created_at,
                member_until=membership.valid.upper,
            )
            for membership in memberships
        ],
        next_cursor=next_cursor,
    )


async def get_organization(db: AsyncSession, org_id: uuid.UUID) -> OrganizationResponse:
    """The organization; the caller's membership is checked by the route.

    Raises:
        OrganizationNotFoundError: It does not exist.
    """
    organization = await crud.get_organization(db, org_id)
    if organization is None:  # pragma: no cover - the membership check found it
        raise OrganizationNotFoundError
    return _response(organization)


async def rename_organization(
    db: AsyncSession,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    name: str,
    ip_address: str | None,
) -> OrganizationResponse:
    """Rename the organization.

    Args:
        db: The request's session; committed here.
        org_id: The organization.
        actor_id: The signed-in member.
        name: The new name.
        ip_address: Client IP, for the audit event.

    Returns:
        The renamed organization.

    Raises:
        OrganizationNotFoundError: It does not exist.
    """
    organization = await crud.lock_organization(db, org_id)
    if organization is None:  # pragma: no cover - the membership check found it
        raise OrganizationNotFoundError
    organization.name = name
    await db.flush()
    await audit(
        db,
        AuditEventType.ORGANIZATION_RENAMED,
        actor_id=actor_id,
        org_id=org_id,
        ip_address=ip_address,
    )
    response = _response(organization)
    await db.commit()
    return response


def _response(organization: Organization) -> OrganizationResponse:
    return OrganizationResponse(
        id=organization.id,
        name=organization.name,
        created_at=organization.created_at,
        updated_at=organization.updated_at,
    )
