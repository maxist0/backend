"""Assigning and revoking an organization's roles for members and groups.

Rules: documentation/organizations.md#rules.
"""

import uuid
from datetime import datetime

from sqlalchemy.dialects.postgresql import Range
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import OrgRole, Page, Pagination, Registry, database_now, get_logger
from app.modules.organizations import crud
from app.modules.organizations.errors import (
    GroupNotFoundError,
    NotAMemberError,
    OrganizationNotFoundError,
    OwnerNotAssignableToGroupError,
    OwnRoleAssignmentError,
    RoleAssignmentNotFoundError,
    RoleAssignmentOverlapError,
    RoleHasHolderLimitError,
    RoleLimitReachedError,
    RoleNotFoundError,
)
from app.modules.organizations.models import (
    OrganizationRole,
    OrgRoleAssignment,
    PrincipalType,
)
from app.modules.organizations.schemas import (
    CreateRoleAssignmentRequest,
    RoleAssignmentResponse,
)
from app.modules.organizations.service._shared import (
    Access,
    AuditEventType,
    assignment_details,
    assignment_response,
    audit,
    check_may_manage,
    require_permanent_owner,
    revoke_assignment,
    target_user,
    validity,
)

logger = get_logger(__name__)


async def list_role_assignments(
    db: AsyncSession,
    org_id: uuid.UUID,
    page: Pagination,
    *,
    user_id: uuid.UUID | None,
    group_id: uuid.UUID | None,
    role_id: uuid.UUID | None,
    include_closed: bool,
) -> Page[RoleAssignmentResponse]:
    """One page of the organization's role assignments, newest first.

    Args:
        db: The request's session, bound to the organization.
        org_id: The organization.
        page: The route's pagination.
        user_id: Only this member's own assignments.
        group_id: Only this group's assignments.
        role_id: Only this role.
        include_closed: Also revoked and ended ones (the history).

    Returns:
        The page.
    """
    rows, next_cursor = await crud.list_assignments(
        db,
        org_id,
        page,
        user_id=user_id,
        group_id=group_id,
        role_id=role_id,
        include_closed=include_closed,
    )
    now = await database_now(db)
    return Page(
        items=[assignment_response(row, now) for row in rows], next_cursor=next_cursor
    )


async def check_holder_limit(
    db: AsyncSession, role: OrganizationRole, valid: Range[datetime]
) -> None:
    """Refuse a new holder of a limited role whose range would overfill it.

    Counts the user assignments that overlap `valid`; the caller holds the
    role's row lock (`crud.get_role(..., lock=True)`), so two requests
    cannot both take the last place.

    Raises:
        RoleLimitReachedError: `max_holders` assignments overlap `valid`.
    """
    if role.max_holders is None:
        return
    held = await crud.count_overlapping_holders(db, role.org_id, role.id, valid)
    if held >= role.max_holders:
        raise RoleLimitReachedError


async def assign_role(
    db: AsyncSession,
    registry: Registry,
    org_id: uuid.UUID,
    actor: Access,
    actor_id: uuid.UUID,
    body: CreateRoleAssignmentRequest,
    ip_address: str | None,
) -> RoleAssignmentResponse:
    """Give a member or a group a role of the organization for a time range.

    Args:
        db: The request's session, bound to the organization; committed here.
        registry: The app's registry.
        org_id: The organization.
        actor: What the caller holds in it.
        actor_id: The signed-in member.
        body: Who (`user_id` or `group_id`) gets which role for which range, and why.
        ip_address: Client IP, for the audit event.

    Returns:
        The new assignment.

    Raises:
        OwnRoleAssignmentError: The caller names themselves, or a group they
            are an active or scheduled member of.
        RoleNotFoundError: No role of the organization has the id.
        GroupNotFoundError: No group of the organization has the id.
        OwnerNotAssignableToGroupError: The owner role for a group.
        RoleHasHolderLimitError: A role with a holder limit for a group.
        OwnerOnlyError: The role is `owner` and the caller is none.
        RoleExceedsOwnPermissionsError: The role holds more than the caller.
        NotAMemberError: The user is no active member.
        InvalidValidityRangeError: The end is not after the start.
        RoleAssignmentOverlapError: The principal holds the role in that range.
        RoleLimitReachedError: The role has as many holders in that range as
            it allows.
    """
    if body.user_id == actor_id:
        raise OwnRoleAssignmentError
    # Lock order: organizations, memberships, org_roles, org_groups,
    # org_group_members, org_role_assignments.
    if await crud.lock_organization(db, org_id) is None:  # pragma: no cover
        raise OrganizationNotFoundError
    role = await crud.get_role(db, org_id, body.role_id)
    if role is None:
        raise RoleNotFoundError
    if body.group_id is not None:
        principal_type, principal_id = PrincipalType.GROUP, body.group_id
        await _check_group_principal(db, org_id, actor_id, role, body.group_id)
    elif body.user_id is not None:
        principal_type, principal_id = PrincipalType.USER, body.user_id
    else:  # pragma: no cover - the request schema needs exactly one
        raise RoleNotFoundError
    check_may_manage(registry, actor, role)
    if principal_type is PrincipalType.USER:
        if await crud.get_active_membership(db, org_id, principal_id) is None:
            raise NotAMemberError
        if role.max_holders is not None:
            role = await crud.get_role(db, org_id, role.id, lock=True)
            if role is None:  # pragma: no cover - read in this transaction
                raise RoleNotFoundError
    now = await database_now(db)
    valid = validity(now, body.starts_at, body.ends_at)
    if await crud.has_overlapping_assignment(
        db, org_id, role.id, principal_type, principal_id, valid
    ):
        raise RoleAssignmentOverlapError
    await check_holder_limit(db, role, valid)
    row = OrgRoleAssignment(
        org_id=org_id,
        role_id=role.id,
        principal_type=principal_type,
        principal_id=principal_id,
        valid=valid,
        granted_by=actor_id,
        grant_reason=body.reason,
    )
    await crud.add_rows(db, row)
    await audit(
        db,
        AuditEventType.ROLE_ASSIGNED,
        actor_id=actor_id,
        org_id=org_id,
        target_user_id=target_user(row),
        details={
            **assignment_details(row),
            "starts_at": valid.lower.isoformat() if valid.lower else None,
            "ends_at": valid.upper.isoformat() if valid.upper else None,
        },
        ip_address=ip_address,
    )
    response = assignment_response(row, now)
    await db.commit()
    logger.info(
        "organizations.role_assigned",
        org_id=str(org_id),
        user_id=str(body.user_id) if body.user_id else None,
        group_id=str(body.group_id) if body.group_id else None,
        assignment_id=str(row.id),
    )
    return response


async def _check_group_principal(
    db: AsyncSession,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    role: OrganizationRole,
    group_id: uuid.UUID,
) -> None:
    """Refuse a group that cannot receive `role` from this caller."""
    if role.builtin_key is OrgRole.OWNER:
        raise OwnerNotAssignableToGroupError
    if role.max_holders is not None:
        raise RoleHasHolderLimitError
    if await crud.get_group(db, org_id, group_id) is None:
        raise GroupNotFoundError
    # Giving one's own group a role changes one's own assignments.
    if await crud.is_open_group_member(db, org_id, group_id, actor_id):
        raise OwnRoleAssignmentError


async def revoke_role(  # noqa: PLR0913 - the request's facts
    db: AsyncSession,
    registry: Registry,
    org_id: uuid.UUID,
    actor: Access,
    actor_id: uuid.UUID,
    assignment_id: uuid.UUID,
    *,
    reason: str | None,
    ip_address: str | None,
) -> RoleAssignmentResponse:
    """End a member's or a group's role now, or cancel a scheduled one.

    Args:
        db: The request's session, bound to the organization; committed here.
        registry: The app's registry.
        org_id: The organization.
        actor: What the caller holds in it.
        actor_id: The signed-in member.
        assignment_id: The assignment.
        reason: Why, shown in the history.
        ip_address: Client IP, for the audit event.

    Returns:
        The revoked assignment.

    Raises:
        RoleAssignmentNotFoundError: Unknown, revoked or ended.
        OwnRoleAssignmentError: It is the caller's own, or one of a group the
            caller is an active or scheduled member of.
        OwnerOnlyError: The role is `owner` and the caller is none.
        RoleExceedsOwnPermissionsError: The role holds more than the caller.
        LastOwnerError: It is the last open-ended owner assignment.
    """
    if await crud.lock_organization(db, org_id) is None:  # pragma: no cover
        raise OrganizationNotFoundError
    row = await crud.lock_open_assignment(db, org_id, assignment_id)
    if row is None:
        raise RoleAssignmentNotFoundError
    if row.principal_type is PrincipalType.USER and row.principal_id == actor_id:
        raise OwnRoleAssignmentError
    if row.principal_type is PrincipalType.GROUP and await crud.is_open_group_member(
        db, org_id, row.principal_id, actor_id
    ):
        raise OwnRoleAssignmentError
    role = await crud.get_role(db, org_id, row.role_id)
    if (
        role is None
    ):  # pragma: no cover - roles are soft deleted with no open assignment
        raise RoleAssignmentNotFoundError
    check_may_manage(registry, actor, role)
    if role.builtin_key is OrgRole.OWNER:
        await require_permanent_owner(db, org_id, except_assignment=row.id)
    await revoke_assignment(
        db, row, actor_id=actor_id, reason=reason, ip_address=ip_address
    )
    response = assignment_response(row, await database_now(db))
    await db.commit()
    logger.info(
        "organizations.role_revoked", org_id=str(org_id), assignment_id=str(row.id)
    )
    return response
