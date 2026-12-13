"""Helpers of several organization use cases: audit, resolution, rule checks."""

import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from sqlalchemy.dialects.postgresql import Range
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import (
    RESOLVE_SECONDS,
    ActorType,
    AuditValue,
    InvalidValidityRangeError,
    OrgRole,
    Registry,
    database_now,
    record_audit,
)
from app.modules.organizations import crud
from app.modules.organizations.errors import (
    LastOwnerError,
    OwnerOnlyError,
    RoleExceedsOwnPermissionsError,
)
from app.modules.organizations.models import OrganizationRole, OrgRoleAssignment
from app.modules.organizations.schemas import RoleAssignmentResponse
from app.modules.permissions.schemas import AssignmentStatus


class AuditEventType(StrEnum):
    """Audit event types of the organizations module (`organizations.<value>`)."""

    ORGANIZATION_CREATED = "organization_created"
    ORGANIZATION_RENAMED = "organization_renamed"
    MEMBER_REMOVED = "member_removed"
    MEMBER_LEFT = "member_left"
    ROLE_ASSIGNED = "role_assigned"
    ROLE_REVOKED = "role_revoked"
    INVITATION_CREATED = "invitation_created"
    INVITATION_REVOKED = "invitation_revoked"
    INVITATION_ACCEPTED = "invitation_accepted"
    INVITATION_DECLINED = "invitation_declined"


# Outbox topic: a new invitation waits for its mail.
INVITATION_CREATED = "organizations.invitation_created"
TOPICS = (INVITATION_CREATED,)

# Runtime settings this module declares.
INVITATION_DAYS = "organizations.invitation_days"
OPEN_INVITATIONS_MAX = "organizations.open_invitations_max"


@dataclass(frozen=True, slots=True)
class Access:
    """What a user holds in one organization right now.

    Attributes:
        role_ids: The active roles.
        permissions: The closure of their permissions.
        owner: Holds the owner role.
    """

    role_ids: frozenset[uuid.UUID]
    permissions: frozenset[str]
    owner: bool


async def audit(
    db: AsyncSession,
    event: AuditEventType,
    *,
    actor_id: uuid.UUID,
    org_id: uuid.UUID,
    target_user_id: uuid.UUID | None = None,
    details: Mapping[str, AuditValue] | None = None,
    ip_address: str | None = None,
) -> None:
    """Add an `organizations.*` audit event to the caller's transaction."""
    await record_audit(
        db,
        f"organizations.{event.value}",
        actor_type=ActorType.USER,
        actor_user_id=actor_id,
        target_user_id=target_user_id,
        org_id=org_id,
        details=details,
        ip_address=ip_address,
    )


def role_permissions(registry: Registry, role: OrganizationRole) -> frozenset[str]:
    """What a role holds, implications included.

    Default roles hold what the module declarations give them; custom roles
    follow with M1.2 slice 3.
    """
    if role.builtin_key is None:
        return frozenset()
    return registry.org_role_permissions[role.builtin_key]


async def resolve_access(
    db: AsyncSession, registry: Registry, org_id: uuid.UUID, user_id: uuid.UUID
) -> Access:
    """The user's roles and permissions in the organization right now.

    One query per call; the caller has checked the active membership and
    bound the session to the organization. See
    documentation/organizations.md#checking.
    """
    with RESOLVE_SECONDS.labels(scope="organization").time():
        roles = await crud.active_roles_of_user(db, org_id, user_id)
        held: set[str] = set()
        for role in roles:
            held |= role_permissions(registry, role)
    return Access(
        role_ids=frozenset(role.id for role in roles),
        permissions=frozenset(held),
        owner=any(role.builtin_key is OrgRole.OWNER for role in roles),
    )


def check_may_manage(
    registry: Registry, caller: Access, role: OrganizationRole
) -> None:
    """Refuse a caller who may not assign or revoke `role`.

    Only owners handle the owner role; everyone else handles only roles
    whose permissions they hold themselves (no escalation).

    Raises:
        OwnerOnlyError: The role is `owner` and the caller is none.
        RoleExceedsOwnPermissionsError: The role holds more than the caller.
    """
    if role.builtin_key is OrgRole.OWNER and not caller.owner:
        raise OwnerOnlyError
    if not caller.owner and not role_permissions(registry, role) <= caller.permissions:
        raise RoleExceedsOwnPermissionsError


async def require_permanent_owner(
    db: AsyncSession,
    org_id: uuid.UUID,
    *,
    except_assignment: uuid.UUID | None = None,
    except_user: uuid.UUID | None = None,
) -> None:
    """Refuse a change that would leave no open-ended owner.

    The caller holds the organization row lock.

    Raises:
        LastOwnerError: No other owner assignment without an end would remain.
    """
    owner_role = await crud.get_builtin_role(db, org_id, OrgRole.OWNER)
    if owner_role is None:  # pragma: no cover - created with the organization
        raise LastOwnerError
    remaining = await crud.count_permanent_owners(
        db,
        org_id,
        owner_role.id,
        except_assignment=except_assignment,
        except_user=except_user,
    )
    if remaining == 0:
        raise LastOwnerError


def validity(
    now: datetime, starts_at: datetime | None, ends_at: datetime | None
) -> Range[datetime]:
    """`[start, end)` from a request; a missing or past start means `now`.

    Raises:
        InvalidValidityRangeError: The end is not after the start.
    """
    start = max(starts_at, now) if starts_at is not None else now
    if ends_at is not None and ends_at <= start:
        raise InvalidValidityRangeError
    return Range(start, ends_at, bounds="[)")


def end_now(valid: Range[datetime], now: datetime) -> Range[datetime]:
    """`valid` ended at `now`; a range that has not started keeps its start."""
    start = valid.lower
    if start is not None and start < now:
        return Range(start, now, bounds="[)")
    return valid


def assignment_response(
    row: OrgRoleAssignment, now: datetime
) -> RoleAssignmentResponse:
    """The API view of an assignment, with its status at `now`."""
    end = row.valid.upper
    # CHECK `valid_has_start` keeps the start; the fallback only narrows the type.
    start = row.valid.lower or row.created_at
    if row.revoked_at is not None:
        status = AssignmentStatus.REVOKED
    elif start > now:
        status = AssignmentStatus.SCHEDULED
    elif end is not None and end <= now:
        status = AssignmentStatus.ENDED
    else:
        status = AssignmentStatus.ACTIVE
    return RoleAssignmentResponse(
        id=row.id,
        role_id=row.role_id,
        user_id=row.principal_id,
        status=status,
        starts_at=start,
        ends_at=end,
        granted_by=row.granted_by,
        grant_reason=row.grant_reason,
        created_at=row.created_at,
        revoked_at=row.revoked_at,
        revoked_by=row.revoked_by,
        revoke_reason=row.revoke_reason,
    )


async def revoke_assignment(
    db: AsyncSession,
    row: OrgRoleAssignment,
    *,
    actor_id: uuid.UUID,
    reason: str | None,
    ip_address: str | None,
) -> None:
    """End a locked, open assignment now and audit it."""
    now = await database_now(db)
    row.revoked_at = now
    row.revoked_by = actor_id
    row.revoke_reason = reason
    row.valid = end_now(row.valid, now)
    await db.flush()
    await audit(
        db,
        AuditEventType.ROLE_REVOKED,
        actor_id=actor_id,
        org_id=row.org_id,
        target_user_id=row.principal_id,
        details={"assignment_id": str(row.id), "role_id": str(row.role_id)},
        ip_address=ip_address,
    )
