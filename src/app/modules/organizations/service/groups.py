"""Groups of an organization's members: listing, creating, changing, deleting.

Rules: documentation/organizations.md#groups.
"""

import uuid

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import (
    Page,
    Pagination,
    Registry,
    constraint_name,
    database_now,
    get_logger,
    runtime_setting,
)
from app.modules.organizations import crud
from app.modules.organizations.errors import (
    GroupLimitReachedError,
    GroupNameTakenError,
    GroupNotFoundError,
    OrganizationNotFoundError,
)
from app.modules.organizations.models import GROUP_NAME_INDEX, OrgGroup, PrincipalType
from app.modules.organizations.schemas import (
    CreateGroupRequest,
    GroupResponse,
    UpdateGroupRequest,
)
from app.modules.organizations.service._shared import (
    GROUPS_MAX,
    Access,
    AuditEventType,
    audit,
    check_group_within,
    end_group_membership,
    revoke_assignment,
)

logger = get_logger(__name__)

# Revoke and remove reason of what deleting a group takes along.
GROUP_DELETED = "group_deleted"


async def list_groups(
    db: AsyncSession, org_id: uuid.UUID, page: Pagination
) -> Page[GroupResponse]:
    """One page of the organization's groups, newest first.

    Args:
        db: The request's session, bound to the organization.
        org_id: The organization.
        page: The route's pagination.

    Returns:
        The page.
    """
    rows, next_cursor = await crud.list_groups(db, org_id, page)
    return Page(items=[_response(row) for row in rows], next_cursor=next_cursor)


async def create_group(
    db: AsyncSession,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    body: CreateGroupRequest,
    ip_address: str | None,
) -> GroupResponse:
    """Create a group without members.

    Args:
        db: The request's session, bound to the organization; committed here.
        org_id: The organization.
        actor_id: The signed-in member.
        body: Name and description.
        ip_address: Client IP, for the audit event.

    Returns:
        The new group.

    Raises:
        GroupLimitReachedError: The organization has as many groups as allowed.
        GroupNameTakenError: Another group has the name.
    """
    # The organization lock makes the limit exact.
    if await crud.lock_organization(db, org_id) is None:  # pragma: no cover
        raise OrganizationNotFoundError
    if await crud.count_groups(db, org_id) >= runtime_setting(GROUPS_MAX, int):
        raise GroupLimitReachedError
    group = OrgGroup(org_id=org_id, name=body.name, description=body.description)
    await _flush_group(db, group)
    await audit(
        db,
        AuditEventType.GROUP_CREATED,
        actor_id=actor_id,
        org_id=org_id,
        details={"group_id": str(group.id)},
        ip_address=ip_address,
    )
    response = _response(group)
    await db.commit()
    logger.info(
        "organizations.group_created", org_id=str(org_id), group_id=str(group.id)
    )
    return response


async def update_group(
    db: AsyncSession,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    group_id: uuid.UUID,
    body: UpdateGroupRequest,
    ip_address: str | None,
) -> GroupResponse:
    """Rename a group or change its description; nothing is written without a change.

    Args:
        db: The request's session, bound to the organization; committed here.
        org_id: The organization.
        actor_id: The signed-in member.
        group_id: The group.
        body: The fields to change.
        ip_address: Client IP, for the audit event.

    Returns:
        The group as it is now.

    Raises:
        GroupNotFoundError: No group of the organization has the id.
        GroupNameTakenError: Another group has the name.
    """
    group = await crud.get_group(db, org_id, group_id, lock=True)
    if group is None:
        raise GroupNotFoundError
    fields = body.model_fields_set
    changed = False
    if "name" in fields and body.name is not None and body.name != group.name:
        group.name = body.name
        changed = True
    if "description" in fields and body.description != group.description:
        group.description = body.description
        changed = True
    if changed:
        await _flush_group(db, group)
        await audit(
            db,
            AuditEventType.GROUP_UPDATED,
            actor_id=actor_id,
            org_id=org_id,
            details={"group_id": str(group.id)},
            ip_address=ip_address,
        )
    response = _response(group)
    await db.commit()
    return response


async def delete_group(
    db: AsyncSession,
    registry: Registry,
    org_id: uuid.UUID,
    actor: Access,
    actor_id: uuid.UUID,
    group_id: uuid.UUID,
    ip_address: str | None,
) -> None:
    """Soft delete a group: end its member rows and revoke its role assignments.

    One transaction; the rows stay as history with the reason `group_deleted`.

    Args:
        db: The request's session, bound to the organization; committed here.
        registry: The app's registry.
        org_id: The organization.
        actor: What the caller holds in it.
        actor_id: The signed-in member.
        group_id: The group.
        ip_address: Client IP, for the audit events.

    Raises:
        GroupNotFoundError: No group of the organization has the id.
        GroupExceedsOwnPermissionsError: A role of the group holds more than
            the caller.
    """
    # Lock order: organizations, org_roles, org_groups, org_group_members,
    # org_role_assignments.
    if await crud.lock_organization(db, org_id) is None:  # pragma: no cover
        raise OrganizationNotFoundError
    group = await crud.get_group(db, org_id, group_id, lock=True)
    if group is None:
        raise GroupNotFoundError
    check_group_within(
        registry, actor, await crud.open_roles_of_group(db, org_id, group.id)
    )
    now = await database_now(db)
    members = await crud.lock_open_group_memberships(db, org_id, group_id=group.id)
    for row in members:
        end_group_membership(row, actor_id=actor_id, reason=GROUP_DELETED, now=now)
    group.deleted_at = now
    await db.flush()
    assignments = await crud.lock_open_assignments_of(
        db, org_id, PrincipalType.GROUP, group.id
    )
    for assignment in assignments:
        await revoke_assignment(
            db,
            assignment,
            actor_id=actor_id,
            reason=GROUP_DELETED,
            ip_address=ip_address,
        )
    await audit(
        db,
        AuditEventType.GROUP_DELETED,
        actor_id=actor_id,
        org_id=org_id,
        details={
            "group_id": str(group.id),
            "members_removed": len(members),
            "assignments_revoked": len(assignments),
        },
        ip_address=ip_address,
    )
    await db.commit()
    logger.info(
        "organizations.group_deleted", org_id=str(org_id), group_id=str(group.id)
    )


async def _flush_group(db: AsyncSession, group: OrgGroup) -> None:
    """Write the group; a taken name is a 409."""
    db.add(group)
    try:
        await db.flush()
    except IntegrityError as exc:
        if constraint_name(exc) != GROUP_NAME_INDEX:
            raise
        raise GroupNameTakenError from None


def _response(group: OrgGroup) -> GroupResponse:
    return GroupResponse(
        id=group.id,
        name=group.name,
        description=group.description,
        created_at=group.created_at,
        updated_at=group.updated_at,
    )
