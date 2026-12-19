"""Members of an organization: listing, removal, leaving, own permissions."""

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.core import Page, Pagination, Registry, database_now, get_logger
from app.modules.organizations import crud
from app.modules.organizations.errors import (
    MemberExceedsOwnPermissionsError,
    MemberNotFoundError,
    OrganizationNotFoundError,
    OwnerOnlyError,
    OwnRoleAssignmentError,
)
from app.modules.organizations.models import PrincipalType
from app.modules.organizations.schemas import MemberResponse, MyPermissionsResponse
from app.modules.organizations.service._shared import (
    MEMBERSHIP_ENDED,
    Access,
    AuditEventType,
    audit,
    end_group_membership,
    end_now,
    require_permanent_owner,
    resolve_access,
    revoke_assignment,
)

logger = get_logger(__name__)


async def list_members(
    db: AsyncSession, org_id: uuid.UUID, page: Pagination
) -> Page[MemberResponse]:
    """One page of the organization's active members with their roles and groups.

    Args:
        db: The request's session, bound to the organization.
        org_id: The organization.
        page: The route's pagination.

    Returns:
        The page, newest membership first.
    """
    memberships, next_cursor = await crud.list_active_memberships(db, org_id, page)
    user_ids = [membership.user_id for membership in memberships]
    users = await crud.get_users(db, user_ids)
    roles = await crud.active_role_ids_of_users(db, org_id, user_ids)
    groups = await crud.active_group_ids_of_users(db, org_id, user_ids)
    return Page(
        items=[
            MemberResponse(
                user_id=membership.user_id,
                username=users[membership.user_id].username,
                display_name=users[membership.user_id].display_name,
                joined_at=membership.valid.lower or membership.created_at,
                member_until=membership.valid.upper,
                roles=roles[membership.user_id],
                groups=groups[membership.user_id],
            )
            for membership in memberships
        ],
        next_cursor=next_cursor,
    )


async def my_permissions(
    db: AsyncSession, org_id: uuid.UUID, user_id: uuid.UUID, access: Access
) -> MyPermissionsResponse:
    """The caller's roles and permissions as the route resolved them, and groups."""
    groups = await crud.active_group_ids_of_users(db, org_id, [user_id])
    return MyPermissionsResponse(
        roles=sorted(access.role_ids),
        groups=groups[user_id],
        permissions=sorted(access.permissions),
    )


async def remove_member(
    db: AsyncSession,
    registry: Registry,
    org_id: uuid.UUID,
    actor: Access,
    actor_id: uuid.UUID,
    user_id: uuid.UUID,
    ip_address: str | None,
) -> None:
    """End another member's membership and revoke their roles.

    Args:
        db: The request's session, bound to the organization; committed here.
        registry: The app's registry.
        org_id: The organization.
        actor: What the caller holds in it.
        actor_id: The signed-in member.
        user_id: The member to remove.
        ip_address: Client IP, for the audit events.

    Raises:
        OwnRoleAssignmentError: The caller names themselves (use leave).
        MemberNotFoundError: The user is no active member.
        OwnerOnlyError: The member is an owner and the caller is none.
        MemberExceedsOwnPermissionsError: The member holds a permission the
            caller does not hold.
        LastOwnerError: The member holds the last open-ended owner role.
    """
    if user_id == actor_id:
        raise OwnRoleAssignmentError
    await _end_membership(
        db,
        registry,
        org_id,
        user_id,
        actor=actor,
        actor_id=actor_id,
        event=AuditEventType.MEMBER_REMOVED,
        ip_address=ip_address,
    )


async def leave(
    db: AsyncSession,
    registry: Registry,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    ip_address: str | None,
) -> None:
    """End the caller's own membership and revoke their roles.

    Raises:
        LastOwnerError: The caller holds the last open-ended owner role.
    """
    await _end_membership(
        db,
        registry,
        org_id,
        user_id,
        actor=None,
        actor_id=user_id,
        event=AuditEventType.MEMBER_LEFT,
        ip_address=ip_address,
    )


async def _end_membership(  # noqa: PLR0913 - the request's facts
    db: AsyncSession,
    registry: Registry,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    *,
    actor: Access | None,
    actor_id: uuid.UUID,
    event: AuditEventType,
    ip_address: str | None,
) -> None:
    # Lock order: organizations, memberships, org_group_members,
    # org_role_assignments.
    if await crud.lock_organization(db, org_id) is None:  # pragma: no cover
        raise OrganizationNotFoundError
    membership = await crud.get_active_membership(db, org_id, user_id, lock=True)
    if membership is None:
        raise MemberNotFoundError
    target = await resolve_access(db, registry, org_id, user_id)
    # No escalation: only owners remove owners (an admin holds what an owner
    # holds today), and nobody removes a member who holds more than they do.
    if actor is not None and not actor.owner:
        if target.owner:
            raise OwnerOnlyError
        if not target.permissions <= actor.permissions:
            raise MemberExceedsOwnPermissionsError
    await require_permanent_owner(db, org_id, except_user=user_id)
    now = await database_now(db)
    membership.valid = end_now(membership.valid, now)
    membership.ended_at = now
    membership.ended_by = actor_id
    for row in await crud.lock_open_group_memberships(db, org_id, user_id=user_id):
        end_group_membership(row, actor_id=actor_id, reason=MEMBERSHIP_ENDED, now=now)
        await audit(
            db,
            AuditEventType.GROUP_MEMBER_REMOVED,
            actor_id=actor_id,
            org_id=org_id,
            target_user_id=user_id,
            details={"group_id": str(row.group_id), "group_member_id": str(row.id)},
            ip_address=ip_address,
        )
    await db.flush()
    for assignment in await crud.lock_open_assignments_of(
        db, org_id, PrincipalType.USER, user_id
    ):
        await revoke_assignment(
            db,
            assignment,
            actor_id=actor_id,
            reason=MEMBERSHIP_ENDED,
            ip_address=ip_address,
        )
    await audit(
        db,
        event,
        actor_id=actor_id,
        org_id=org_id,
        target_user_id=user_id,
        details={"membership_id": str(membership.id)},
        ip_address=ip_address,
    )
    await db.commit()
    logger.info(
        "organizations.membership_ended",
        org_id=str(org_id),
        user_id=str(user_id),
        reason=event.value,
    )
