"""Members of a group: listing, adding and removing them.

Rules: documentation/organizations.md#groups.
"""

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.core import Page, Pagination, Registry, database_now, get_logger
from app.modules.organizations import crud
from app.modules.organizations.errors import (
    GroupMemberNotFoundError,
    GroupMemberOverlapError,
    GroupNotFoundError,
    NotAMemberError,
    OrganizationNotFoundError,
    OwnGroupMembershipError,
)
from app.modules.organizations.models import OrgGroupMember
from app.modules.organizations.schemas import (
    AddGroupMemberRequest,
    GroupMemberResponse,
)
from app.modules.organizations.service._shared import (
    Access,
    AuditEventType,
    audit,
    check_group_within,
    end_group_membership,
    group_member_response,
    validity,
)

logger = get_logger(__name__)


async def list_group_members(
    db: AsyncSession,
    org_id: uuid.UUID,
    group_id: uuid.UUID,
    page: Pagination,
    *,
    include_closed: bool,
) -> Page[GroupMemberResponse]:
    """One page of a group's member rows, newest first.

    Args:
        db: The request's session, bound to the organization.
        org_id: The organization.
        group_id: The group.
        page: The route's pagination.
        include_closed: Also removed and ended rows (the history).

    Returns:
        The page.

    Raises:
        GroupNotFoundError: No group of the organization has the id.
    """
    if await crud.get_group(db, org_id, group_id) is None:
        raise GroupNotFoundError
    rows, next_cursor = await crud.list_group_members(
        db, org_id, group_id, page, include_closed=include_closed
    )
    now = await database_now(db)
    return Page(
        items=[group_member_response(row, now) for row in rows],
        next_cursor=next_cursor,
    )


async def add_group_member(  # noqa: PLR0913 - the request's facts
    db: AsyncSession,
    registry: Registry,
    org_id: uuid.UUID,
    actor: Access,
    actor_id: uuid.UUID,
    group_id: uuid.UUID,
    body: AddGroupMemberRequest,
    *,
    ip_address: str | None,
) -> GroupMemberResponse:
    """Put a member of the organization into a group for a time range.

    Args:
        db: The request's session, bound to the organization; committed here.
        registry: The app's registry.
        org_id: The organization.
        actor: What the caller holds in it.
        actor_id: The signed-in member.
        group_id: The group.
        body: Who, from when, until when.
        ip_address: Client IP, for the audit event.

    Returns:
        The new member row.

    Raises:
        OwnGroupMembershipError: The caller names themselves.
        GroupNotFoundError: No group of the organization has the id.
        GroupExceedsOwnPermissionsError: A role of the group holds more than
            the caller.
        NotAMemberError: The user is no active member of the organization.
        InvalidValidityRangeError: The end is not after the start.
        GroupMemberOverlapError: The user is in the group in that range.
    """
    if body.user_id == actor_id:
        raise OwnGroupMembershipError
    # Lock order: organizations, memberships, org_roles, org_groups,
    # org_group_members. The organization lock serialises the change with
    # every rule that compares what members hold.
    if await crud.lock_organization(db, org_id) is None:  # pragma: no cover
        raise OrganizationNotFoundError
    group = await crud.get_group(db, org_id, group_id)
    if group is None:
        raise GroupNotFoundError
    check_group_within(
        registry, actor, await crud.open_roles_of_group(db, org_id, group.id)
    )
    if await crud.get_active_membership(db, org_id, body.user_id) is None:
        raise NotAMemberError
    now = await database_now(db)
    valid = validity(now, body.starts_at, body.ends_at)
    if await crud.has_overlapping_group_membership(
        db, org_id, group.id, body.user_id, valid
    ):
        raise GroupMemberOverlapError
    row = OrgGroupMember(
        org_id=org_id,
        group_id=group.id,
        user_id=body.user_id,
        valid=valid,
        added_by=actor_id,
    )
    await crud.add_rows(db, row)
    await audit(
        db,
        AuditEventType.GROUP_MEMBER_ADDED,
        actor_id=actor_id,
        org_id=org_id,
        target_user_id=body.user_id,
        details={
            "group_id": str(group.id),
            "group_member_id": str(row.id),
            "starts_at": valid.lower.isoformat() if valid.lower else None,
            "ends_at": valid.upper.isoformat() if valid.upper else None,
        },
        ip_address=ip_address,
    )
    response = group_member_response(row, now)
    await db.commit()
    logger.info(
        "organizations.group_member_added",
        org_id=str(org_id),
        group_id=str(group.id),
        user_id=str(body.user_id),
    )
    return response


async def remove_group_member(  # noqa: PLR0913 - the request's facts
    db: AsyncSession,
    registry: Registry,
    org_id: uuid.UUID,
    actor: Access,
    actor_id: uuid.UUID,
    group_id: uuid.UUID,
    user_id: uuid.UUID,
    *,
    ip_address: str | None,
) -> None:
    """Take a member out of a group now; a scheduled membership never starts.

    Args:
        db: The request's session, bound to the organization; committed here.
        registry: The app's registry.
        org_id: The organization.
        actor: What the caller holds in it.
        actor_id: The signed-in member.
        group_id: The group.
        user_id: The member to remove.
        ip_address: Client IP, for the audit events.

    Raises:
        OwnGroupMembershipError: The caller names themselves.
        GroupNotFoundError: No group of the organization has the id.
        GroupExceedsOwnPermissionsError: A role of the group holds more than
            the caller.
        GroupMemberNotFoundError: The user is neither an active nor a
            scheduled member of the group.
    """
    if user_id == actor_id:
        raise OwnGroupMembershipError
    if await crud.lock_organization(db, org_id) is None:  # pragma: no cover
        raise OrganizationNotFoundError
    group = await crud.get_group(db, org_id, group_id)
    if group is None:
        raise GroupNotFoundError
    check_group_within(
        registry, actor, await crud.open_roles_of_group(db, org_id, group.id)
    )
    rows = await crud.lock_open_group_memberships(
        db, org_id, group_id=group.id, user_id=user_id
    )
    if not rows:
        raise GroupMemberNotFoundError
    now = await database_now(db)
    for row in rows:
        end_group_membership(row, actor_id=actor_id, reason=None, now=now)
        await audit(
            db,
            AuditEventType.GROUP_MEMBER_REMOVED,
            actor_id=actor_id,
            org_id=org_id,
            target_user_id=user_id,
            details={"group_id": str(group.id), "group_member_id": str(row.id)},
            ip_address=ip_address,
        )
    await db.commit()
    logger.info(
        "organizations.group_member_removed",
        org_id=str(org_id),
        group_id=str(group.id),
        user_id=str(user_id),
    )
