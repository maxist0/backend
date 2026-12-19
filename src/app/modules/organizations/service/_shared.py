"""Helpers of several organization use cases: audit, resolution, rule checks."""

import uuid
from collections.abc import Collection, Iterable, Mapping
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
    GroupExceedsOwnPermissionsError,
    LastOwnerError,
    OwnerOnlyError,
    RoleExceedsOwnPermissionsError,
    UnknownPermissionError,
)
from app.modules.organizations.models import (
    OrganizationRole,
    OrgGroupMember,
    OrgRoleAssignment,
    PrincipalType,
)
from app.modules.organizations.schemas import (
    GroupMemberResponse,
    RoleAssignmentResponse,
)
from app.modules.permissions.schemas import AssignmentStatus


class AuditEventType(StrEnum):
    """Audit event types of the organizations module (`organizations.<value>`)."""

    ORGANIZATION_CREATED = "organization_created"
    ORGANIZATION_RENAMED = "organization_renamed"
    MEMBER_REMOVED = "member_removed"
    MEMBER_LEFT = "member_left"
    ROLE_ASSIGNED = "role_assigned"
    ROLE_REVOKED = "role_revoked"
    ROLE_TRANSFERRED = "role_transferred"
    ROLE_CREATED = "role_created"
    ROLE_UPDATED = "role_updated"
    ROLE_DELETED = "role_deleted"
    GROUP_CREATED = "group_created"
    GROUP_UPDATED = "group_updated"
    GROUP_DELETED = "group_deleted"
    GROUP_MEMBER_ADDED = "group_member_added"
    GROUP_MEMBER_REMOVED = "group_member_removed"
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
CUSTOM_ROLES_MAX = "organizations.custom_roles_max"
GROUPS_MAX = "organizations.groups_max"

# Revoke and remove reason of what a membership end takes along.
MEMBERSHIP_ENDED = "membership_ended"


@dataclass(frozen=True, slots=True)
class Access:
    """What a user holds in one organization right now.

    Attributes:
        role_ids: The roles held, directly or through a group.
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


def permissions_of(
    registry: Registry, builtin_key: OrgRole | None, stored: Iterable[str]
) -> frozenset[str]:
    """What a role holds, implications included.

    A default role holds what the module declarations give it. A custom role
    holds the closure of its ticked names; a name the registry no longer
    knows as an organization permission is ignored (fail closed).

    Args:
        registry: The app's registry.
        builtin_key: The default role's key; None for a custom role.
        stored: The names ticked for a custom role.

    Returns:
        Every organization permission the role holds.
    """
    if builtin_key is not None:
        return registry.org_role_permissions[builtin_key]
    held: set[str] = set()
    for name in stored:
        declared = registry.permissions.get(name)
        if declared is not None and declared.scope == "organization":
            held |= registry.permission_closure[name]
    return frozenset(held)


def role_permissions(registry: Registry, role: OrganizationRole) -> frozenset[str]:
    """What a loaded role holds, implications included (`permissions_of`)."""
    return permissions_of(
        registry, role.builtin_key, (row.permission for row in role.permission_rows)
    )


async def resolve_access(
    db: AsyncSession, registry: Registry, org_id: uuid.UUID, user_id: uuid.UUID
) -> Access:
    """The user's roles and permissions in the organization right now.

    The roles held directly and through the user's active groups, with
    their ticked permissions, in one query; the caller has checked the
    active membership and bound the session to the organization. See
    documentation/organizations.md#checking.
    """
    with RESOLVE_SECONDS.labels(scope="organization").time():
        grants = await crud.active_role_grants(db, org_id, user_id)
        held: set[str] = set()
        for grant in grants:
            held |= permissions_of(registry, grant.builtin_key, grant.stored)
    return Access(
        role_ids=frozenset(grant.role_id for grant in grants),
        permissions=frozenset(held),
        owner=any(grant.builtin_key is OrgRole.OWNER for grant in grants),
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


def check_group_within(
    registry: Registry, caller: Access, group_roles: Iterable[OrganizationRole]
) -> None:
    """Refuse a caller who would change who holds more than they do.

    Adding someone to a group, removing someone or deleting the group
    changes what its members hold: the roles assigned to it (active or
    scheduled) must be within the caller's permissions, owners exempt.

    Raises:
        GroupExceedsOwnPermissionsError: A role of the group holds more.
    """
    if caller.owner:
        return
    for role in group_roles:
        if not role_permissions(registry, role) <= caller.permissions:
            raise GroupExceedsOwnPermissionsError


def check_known_permissions(
    registry: Registry, names: Collection[str]
) -> frozenset[str]:
    """The submitted names as a set, if each is a declared organization permission.

    `.own` variants count: the registry declares them.

    Raises:
        UnknownPermissionError: Some name is none; the extension
            `permissions` lists them.
    """
    unknown = sorted(
        {
            name
            for name in names
            if (declared := registry.permissions.get(name)) is None
            or declared.scope != "organization"
        }
    )
    if unknown:
        raise UnknownPermissionError(permissions=unknown)
    return frozenset(names)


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


def range_status(
    valid: Range[datetime],
    cancelled_at: datetime | None,
    start: datetime,
    now: datetime,
) -> AssignmentStatus:
    """Where a history row with a time range stands at `now`."""
    end = valid.upper
    if cancelled_at is not None:
        return AssignmentStatus.REVOKED
    if start > now:
        return AssignmentStatus.SCHEDULED
    if end is not None and end <= now:
        return AssignmentStatus.ENDED
    return AssignmentStatus.ACTIVE


def assignment_response(
    row: OrgRoleAssignment, now: datetime
) -> RoleAssignmentResponse:
    """The API view of an assignment, with its status at `now`."""
    # CHECK `valid_has_start` keeps the start; the fallback only narrows the type.
    start = row.valid.lower or row.created_at
    is_user = row.principal_type is PrincipalType.USER
    return RoleAssignmentResponse(
        id=row.id,
        role_id=row.role_id,
        principal_type=row.principal_type,
        user_id=row.principal_id if is_user else None,
        group_id=None if is_user else row.principal_id,
        status=range_status(row.valid, row.revoked_at, start, now),
        starts_at=start,
        ends_at=row.valid.upper,
        granted_by=row.granted_by,
        grant_reason=row.grant_reason,
        created_at=row.created_at,
        revoked_at=row.revoked_at,
        revoked_by=row.revoked_by,
        revoke_reason=row.revoke_reason,
    )


def group_member_response(row: OrgGroupMember, now: datetime) -> GroupMemberResponse:
    """The API view of a group member row, with its status at `now`."""
    start = row.valid.lower or row.created_at
    return GroupMemberResponse(
        id=row.id,
        group_id=row.group_id,
        user_id=row.user_id,
        status=range_status(row.valid, row.removed_at, start, now),
        starts_at=start,
        ends_at=row.valid.upper,
        added_by=row.added_by,
        created_at=row.created_at,
        removed_at=row.removed_at,
        removed_by=row.removed_by,
        remove_reason=row.remove_reason,
    )


def assignment_details(row: OrgRoleAssignment) -> dict[str, AuditValue]:
    """The audit details that identify an assignment and its principal."""
    details: dict[str, AuditValue] = {
        "assignment_id": str(row.id),
        "role_id": str(row.role_id),
    }
    if row.principal_type is PrincipalType.GROUP:
        details["group_id"] = str(row.principal_id)
    return details


def target_user(row: OrgRoleAssignment) -> uuid.UUID | None:
    """The audit target of an assignment: its user, none for a group."""
    return row.principal_id if row.principal_type is PrincipalType.USER else None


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
        target_user_id=target_user(row),
        details=assignment_details(row),
        ip_address=ip_address,
    )


def end_group_membership(
    row: OrgGroupMember, *, actor_id: uuid.UUID, reason: str | None, now: datetime
) -> None:
    """End a locked, open group membership now; a scheduled one never starts."""
    row.removed_at = now
    row.removed_by = actor_id
    row.remove_reason = reason
    row.valid = end_now(row.valid, now)
