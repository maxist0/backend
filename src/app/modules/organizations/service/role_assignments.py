"""Assigning and revoking an organization's roles for members.

Rules: documentation/organizations.md#rules.
"""

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.core import OrgRole, Page, Pagination, Registry, database_now, get_logger
from app.modules.organizations import crud
from app.modules.organizations.errors import (
    NotAMemberError,
    OrganizationNotFoundError,
    OwnRoleAssignmentError,
    RoleAssignmentNotFoundError,
    RoleAssignmentOverlapError,
    RoleNotFoundError,
)
from app.modules.organizations.models import OrgRoleAssignment, PrincipalType
from app.modules.organizations.schemas import (
    CreateRoleAssignmentRequest,
    RoleAssignmentResponse,
)
from app.modules.organizations.service._shared import (
    Access,
    AuditEventType,
    assignment_response,
    audit,
    check_may_manage,
    require_permanent_owner,
    revoke_assignment,
    validity,
)

logger = get_logger(__name__)


async def list_role_assignments(
    db: AsyncSession,
    org_id: uuid.UUID,
    page: Pagination,
    *,
    user_id: uuid.UUID | None,
    role_id: uuid.UUID | None,
    include_closed: bool,
) -> Page[RoleAssignmentResponse]:
    """One page of the organization's role assignments, newest first.

    Args:
        db: The request's session, bound to the organization.
        org_id: The organization.
        page: The route's pagination.
        user_id: Only this member's assignments.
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
        role_id=role_id,
        include_closed=include_closed,
    )
    now = await database_now(db)
    return Page(
        items=[assignment_response(row, now) for row in rows], next_cursor=next_cursor
    )


async def assign_role(
    db: AsyncSession,
    registry: Registry,
    org_id: uuid.UUID,
    actor: Access,
    actor_id: uuid.UUID,
    body: CreateRoleAssignmentRequest,
    ip_address: str | None,
) -> RoleAssignmentResponse:
    """Give a member a role of the organization for a time range.

    Args:
        db: The request's session, bound to the organization; committed here.
        registry: The app's registry.
        org_id: The organization.
        actor: What the caller holds in it.
        actor_id: The signed-in member.
        body: Who gets which role for which range, and why.
        ip_address: Client IP, for the audit event.

    Returns:
        The new assignment.

    Raises:
        OwnRoleAssignmentError: The caller names themselves.
        RoleNotFoundError: No role of the organization has the id.
        OwnerOnlyError: The role is `owner` and the caller is none.
        RoleExceedsOwnPermissionsError: The role holds more than the caller.
        NotAMemberError: The user is no active member.
        InvalidValidityRangeError: The end is not after the start.
        RoleAssignmentOverlapError: The user holds the role in that range.
    """
    if body.user_id == actor_id:
        raise OwnRoleAssignmentError
    # Lock order: organizations, memberships, org_roles, org_role_assignments.
    if await crud.lock_organization(db, org_id) is None:  # pragma: no cover
        raise OrganizationNotFoundError
    role = await crud.get_role(db, org_id, body.role_id)
    if role is None:
        raise RoleNotFoundError
    check_may_manage(registry, actor, role)
    if await crud.get_active_membership(db, org_id, body.user_id) is None:
        raise NotAMemberError
    now = await database_now(db)
    valid = validity(now, body.starts_at, body.ends_at)
    if await crud.has_overlapping_assignment(db, org_id, role.id, body.user_id, valid):
        raise RoleAssignmentOverlapError
    row = OrgRoleAssignment(
        org_id=org_id,
        role_id=role.id,
        principal_type=PrincipalType.USER,
        principal_id=body.user_id,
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
        target_user_id=body.user_id,
        details={
            "assignment_id": str(row.id),
            "role_id": str(role.id),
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
        user_id=str(body.user_id),
        assignment_id=str(row.id),
    )
    return response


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
    """End a member's role now, or cancel a scheduled one.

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
        OwnRoleAssignmentError: It is the caller's own.
        OwnerOnlyError: The role is `owner` and the caller is none.
        RoleExceedsOwnPermissionsError: The role holds more than the caller.
        LastOwnerError: It is the last open-ended owner assignment.
    """
    if await crud.lock_organization(db, org_id) is None:  # pragma: no cover
        raise OrganizationNotFoundError
    row = await crud.lock_open_assignment(db, org_id, assignment_id)
    if row is None:
        raise RoleAssignmentNotFoundError
    if row.principal_id == actor_id:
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
