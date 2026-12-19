"""Handing a role over from one member to another, now or at a set time.

Rules: documentation/organizations.md#transferring-a-role.
"""

import uuid

from sqlalchemy.dialects.postgresql import Range
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import (
    OrgRole,
    PermissionDeniedError,
    Registry,
    database_now,
    get_logger,
)
from app.modules.organizations import crud
from app.modules.organizations.errors import (
    InvalidTransferError,
    NotAMemberError,
    NotRoleHolderError,
    OrganizationNotFoundError,
    OwnRoleAssignmentError,
    RoleAssignmentOverlapError,
    RoleNotFoundError,
)
from app.modules.organizations.models import OrgRoleAssignment, PrincipalType
from app.modules.organizations.schemas import (
    RoleTransferResponse,
    TransferRoleRequest,
)
from app.modules.organizations.service._shared import (
    Access,
    AuditEventType,
    assignment_response,
    audit,
    check_may_manage,
    require_permanent_owner,
)
from app.modules.organizations.service.role_assignments import check_holder_limit

logger = get_logger(__name__)

# The permission that lets a member hand over someone else's role.
ROLE_ASSIGN = "organizations:role.assign"


def may_transfer(caller_id: uuid.UUID, caller: Access, from_user_id: uuid.UUID) -> bool:
    """Whether the caller may ask for this transfer at all.

    The holder hands over their own assignment without `role.assign` (owner
    decision of 2026-12-19); anyone else needs `role.assign`.
    """
    return from_user_id == caller_id or ROLE_ASSIGN in caller.permissions


async def transfer_role(  # noqa: PLR0913 - the request's facts
    db: AsyncSession,
    registry: Registry,
    org_id: uuid.UUID,
    actor: Access,
    actor_id: uuid.UUID,
    role_id: uuid.UUID,
    body: TransferRoleRequest,
    *,
    ip_address: str | None,
) -> RoleTransferResponse:
    """End the giver's assignment of a role and start the receiver's at that instant.

    The receiver's assignment runs from the transfer to the end the giver's
    had. One transaction, so the role's holder count never goes up.

    Args:
        db: The request's session, bound to the organization; committed here.
        registry: The app's registry.
        org_id: The organization.
        actor: What the caller holds in it.
        actor_id: The signed-in member.
        role_id: The role.
        body: Giver, receiver, time and reason.
        ip_address: Client IP, for the audit events.

    Returns:
        The giver's ended assignment and the receiver's new one.

    Raises:
        InvalidTransferError: Giver and receiver are the same.
        PermissionDeniedError: The caller is neither the giver nor holds
            `organizations:role.assign`.
        OwnRoleAssignmentError: A manager names themselves as the receiver.
        RoleNotFoundError: No role of the organization has the id.
        OwnerOnlyError: A manager hands over `owner` and is no owner.
        RoleExceedsOwnPermissionsError: A manager hands over a role that
            holds more than they do.
        NotAMemberError: The receiver is no active member.
        NotRoleHolderError: The giver holds the role directly at that time
            in no assignment.
        RoleAssignmentOverlapError: The receiver holds the role in that range.
        RoleLimitReachedError: The role would have too many holders.
        LastOwnerError: A scheduled owner transfer would leave no open-ended
            owner now.
    """
    if body.from_user_id == body.to_user_id:
        raise InvalidTransferError
    by_holder = body.from_user_id == actor_id
    if not may_transfer(actor_id, actor, body.from_user_id):
        raise PermissionDeniedError
    if not by_holder and body.to_user_id == actor_id:
        raise OwnRoleAssignmentError
    # Lock order: organizations, memberships, org_roles, org_role_assignments.
    if await crud.lock_organization(db, org_id) is None:  # pragma: no cover
        raise OrganizationNotFoundError
    role = await crud.get_role(db, org_id, role_id, lock=True)
    if role is None:
        raise RoleNotFoundError
    if not by_holder:
        check_may_manage(registry, actor, role)
    if await crud.get_active_membership(db, org_id, body.to_user_id) is None:
        raise NotAMemberError
    now = await database_now(db)
    at = max(body.at, now) if body.at is not None else now
    giver = await crud.lock_held_assignment(db, org_id, role.id, body.from_user_id, at)
    if giver is None:
        raise NotRoleHolderError
    received = Range(at, giver.valid.upper, bounds="[)")
    if await crud.has_overlapping_assignment(
        db, org_id, role.id, PrincipalType.USER, body.to_user_id, received
    ):
        raise RoleAssignmentOverlapError
    start = giver.valid.lower
    if start is not None and start < at:
        giver.valid = Range(start, at, bounds="[)")
    else:
        # Handed over at its very start: it never runs, as if cancelled.
        giver.revoked_at = now
        giver.revoked_by = actor_id
        giver.revoke_reason = body.reason
    await db.flush()
    await check_holder_limit(db, role, received)
    row = OrgRoleAssignment(
        org_id=org_id,
        role_id=role.id,
        principal_type=PrincipalType.USER,
        principal_id=body.to_user_id,
        valid=received,
        granted_by=actor_id,
        grant_reason=body.reason,
    )
    await crud.add_rows(db, row)
    if role.builtin_key is OrgRole.OWNER:
        await require_permanent_owner(db, org_id)
    await audit(
        db,
        AuditEventType.ROLE_TRANSFERRED,
        actor_id=actor_id,
        org_id=org_id,
        target_user_id=body.from_user_id,
        details={
            "assignment_id": str(giver.id),
            "to_assignment_id": str(row.id),
            "role_id": str(role.id),
            "at": at.isoformat(),
        },
        ip_address=ip_address,
    )
    await audit(
        db,
        AuditEventType.ROLE_ASSIGNED,
        actor_id=actor_id,
        org_id=org_id,
        target_user_id=body.to_user_id,
        details={
            "assignment_id": str(row.id),
            "role_id": str(role.id),
            "starts_at": at.isoformat(),
            "ends_at": received.upper.isoformat() if received.upper else None,
        },
        ip_address=ip_address,
    )
    response = RoleTransferResponse(
        ended=assignment_response(giver, now), started=assignment_response(row, now)
    )
    await db.commit()
    logger.info(
        "organizations.role_transferred",
        org_id=str(org_id),
        role_id=str(role.id),
        from_assignment_id=str(giver.id),
        to_assignment_id=str(row.id),
    )
    return response
