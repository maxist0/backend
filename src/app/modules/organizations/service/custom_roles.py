"""Custom roles: creating, editing, deleting and previewing an edit.

Rules: documentation/organizations.md#custom-roles.
"""

import uuid
from collections.abc import Collection

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import (
    AuditValue,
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
    BuiltinRoleImmutableError,
    CustomRoleLimitReachedError,
    HoldersExceedLimitError,
    OrganizationNotFoundError,
    OwnRoleEditError,
    RoleAssignedToGroupError,
    RoleExceedsOwnPermissionsError,
    RoleInUseError,
    RoleNameTakenError,
    RoleNotFoundError,
)
from app.modules.organizations.models import (
    ROLE_NAME_INDEX,
    OrganizationRole,
    OrgRoleChange,
    OrgRolePermission,
    PrincipalType,
    RoleChangeAction,
)
from app.modules.organizations.schemas import (
    CreateRoleRequest,
    RolePreviewItem,
    RoleResponse,
    UpdateRoleRequest,
)
from app.modules.organizations.service._shared import (
    CUSTOM_ROLES_MAX,
    Access,
    AuditEventType,
    audit,
    check_known_permissions,
    permissions_of,
    role_permissions,
)
from app.modules.organizations.service.roles import role_response

logger = get_logger(__name__)


def check_role_edit(
    registry: Registry,
    caller: Access,
    role: OrganizationRole,
    proposed: Collection[str] | None = None,
) -> None:
    """Refuse a caller who may not change, or delete, this custom role.

    Owners may change every custom role. Anyone else may change only a role
    they do not hold themselves, directly or through a group, and only while
    both what it holds now and what it would hold are within their own
    permissions (no escalation).

    Args:
        registry: The app's registry.
        caller: What the caller holds.
        role: The role, loaded with its ticked permissions.
        proposed: The new ticked names; None when they do not change.

    Raises:
        BuiltinRoleImmutableError: A default role.
        OwnRoleEditError: The caller holds the role and is no owner.
        RoleExceedsOwnPermissionsError: The role holds, or would hold, a
            permission the caller does not hold.
    """
    if role.builtin_key is not None:
        raise BuiltinRoleImmutableError
    if caller.owner:
        return
    if role.id in caller.role_ids:
        raise OwnRoleEditError
    if not role_permissions(registry, role) <= caller.permissions:
        raise RoleExceedsOwnPermissionsError
    if (
        proposed is not None
        and not permissions_of(registry, None, proposed) <= caller.permissions
    ):
        raise RoleExceedsOwnPermissionsError


async def create_role(
    db: AsyncSession,
    registry: Registry,
    org_id: uuid.UUID,
    actor: Access,
    actor_id: uuid.UUID,
    body: CreateRoleRequest,
    ip_address: str | None,
) -> RoleResponse:
    """Create a custom role of the organization.

    Args:
        db: The request's session, bound to the organization; committed here.
        registry: The app's registry.
        org_id: The organization.
        actor: What the caller holds in it.
        actor_id: The signed-in member.
        body: Name, description, holder limit, ticked permissions, reason.
        ip_address: Client IP, for the audit event.

    Returns:
        The new role.

    Raises:
        UnknownPermissionError: A name is no declared organization permission.
        RoleExceedsOwnPermissionsError: The role would hold more than the caller.
        CustomRoleLimitReachedError: The organization has as many custom
            roles as allowed.
        RoleNameTakenError: Another role has the name.
    """
    ticked = check_known_permissions(registry, body.permissions)
    if not actor.owner and not permissions_of(registry, None, ticked) <= (
        actor.permissions
    ):
        raise RoleExceedsOwnPermissionsError
    # The organization lock makes the limit exact; lock order in
    # documentation/authentication.md#serialisation.
    if await crud.lock_organization(db, org_id) is None:  # pragma: no cover
        raise OrganizationNotFoundError
    if await crud.count_custom_roles(db, org_id) >= runtime_setting(
        CUSTOM_ROLES_MAX, int
    ):
        raise CustomRoleLimitReachedError
    role = OrganizationRole(
        org_id=org_id,
        name=body.name,
        description=body.description,
        max_holders=body.max_holders,
        permission_rows=[
            OrgRolePermission(org_id=org_id, permission=name) for name in sorted(ticked)
        ],
    )
    await _flush_role(db, role)
    diff: dict[str, object] = {
        "name": [None, role.name],
        "description": [None, role.description],
        "max_holders": [None, role.max_holders],
        "permissions_added": sorted(ticked),
        "permissions_removed": [],
    }
    await _record_change(
        db,
        role,
        RoleChangeAction.CREATED,
        actor_id=actor_id,
        diff=diff,
        reason=body.reason,
        ip_address=ip_address,
    )
    response = role_response(registry, role)
    await db.commit()
    logger.info("organizations.role_created", org_id=str(org_id), role_id=str(role.id))
    return response


async def update_role(  # noqa: PLR0913 - the request's facts
    db: AsyncSession,
    registry: Registry,
    org_id: uuid.UUID,
    actor: Access,
    actor_id: uuid.UUID,
    role_id: uuid.UUID,
    body: UpdateRoleRequest,
    *,
    ip_address: str | None,
) -> RoleResponse:
    """Change a custom role's name, description, holder limit or permissions.

    A field left out of the request stays; nothing is written when nothing
    changes.

    Args:
        db: The request's session, bound to the organization; committed here.
        registry: The app's registry.
        org_id: The organization.
        actor: What the caller holds in it.
        actor_id: The signed-in member.
        role_id: The role.
        body: The fields to change and the reason.
        ip_address: Client IP, for the audit event.

    Returns:
        The role as it is now.

    Raises:
        UnknownPermissionError: A name is no declared organization permission.
        RoleNotFoundError: No role of the organization has the id.
        BuiltinRoleImmutableError: A default role.
        OwnRoleEditError: The caller holds the role and is no owner.
        RoleExceedsOwnPermissionsError: The role holds, or would hold, more
            than the caller.
        RoleAssignedToGroupError: A holder limit for a role assigned to a group.
        HoldersExceedLimitError: A holder limit below the active and
            scheduled holders.
        RoleNameTakenError: Another role has the name.
    """
    fields = body.model_fields_set
    proposed = (
        check_known_permissions(registry, body.permissions)
        if body.permissions is not None
        else None
    )
    # Lock order: organizations, org_roles, org_role_permissions,
    # org_role_changes. The organization lock serialises the edit with
    # assignments, which check what the role holds.
    if await crud.lock_organization(db, org_id) is None:  # pragma: no cover
        raise OrganizationNotFoundError
    role = await crud.get_role(db, org_id, role_id, lock=True)
    if role is None:
        raise RoleNotFoundError
    check_role_edit(registry, actor, role, proposed)
    diff: dict[str, object] = {}
    if "name" in fields and body.name is not None and body.name != role.name:
        diff["name"] = [role.name, body.name]
        role.name = body.name
    if "description" in fields and body.description != role.description:
        diff["description"] = [role.description, body.description]
        role.description = body.description
    if "max_holders" in fields and body.max_holders != role.max_holders:
        await _check_new_limit(db, role, body.max_holders)
        diff["max_holders"] = [role.max_holders, body.max_holders]
        role.max_holders = body.max_holders
    if proposed is not None:
        current = {row.permission for row in role.permission_rows}
        added, removed = sorted(proposed - current), sorted(current - proposed)
        if added or removed:
            diff["permissions_added"] = added
            diff["permissions_removed"] = removed
            role.permission_rows = [
                row for row in role.permission_rows if row.permission in proposed
            ] + [OrgRolePermission(org_id=org_id, permission=name) for name in added]
    if not diff:
        response = role_response(registry, role)
        await db.commit()
        return response
    await _flush_role(db, role)
    await _record_change(
        db,
        role,
        RoleChangeAction.UPDATED,
        actor_id=actor_id,
        diff=diff,
        reason=body.reason,
        ip_address=ip_address,
    )
    response = role_response(registry, role)
    await db.commit()
    logger.info("organizations.role_updated", org_id=str(org_id), role_id=str(role.id))
    return response


async def delete_role(
    db: AsyncSession,
    registry: Registry,
    org_id: uuid.UUID,
    actor: Access,
    actor_id: uuid.UUID,
    role_id: uuid.UUID,
    ip_address: str | None,
) -> None:
    """Soft delete a custom role that nobody holds and no invitation offers.

    Args:
        db: The request's session, bound to the organization; committed here.
        registry: The app's registry.
        org_id: The organization.
        actor: What the caller holds in it.
        actor_id: The signed-in member.
        role_id: The role.
        ip_address: Client IP, for the audit event.

    Raises:
        RoleNotFoundError: No role of the organization has the id.
        BuiltinRoleImmutableError: A default role.
        OwnRoleEditError: The caller holds the role and is no owner.
        RoleExceedsOwnPermissionsError: The role holds more than the caller.
        RoleInUseError: It has an active or scheduled assignment or an open
            invitation.
    """
    if await crud.lock_organization(db, org_id) is None:  # pragma: no cover
        raise OrganizationNotFoundError
    role = await crud.get_role(db, org_id, role_id, lock=True)
    if role is None:
        raise RoleNotFoundError
    check_role_edit(registry, actor, role)
    if await crud.role_in_use(db, org_id, role.id):
        raise RoleInUseError
    now = await database_now(db)
    role.deleted_at = now
    await db.flush()
    await _record_change(
        db,
        role,
        RoleChangeAction.DELETED,
        actor_id=actor_id,
        diff={"deleted_at": [None, now.isoformat()]},
        reason=None,
        ip_address=ip_address,
    )
    await db.commit()
    logger.info("organizations.role_deleted", org_id=str(org_id), role_id=str(role.id))


async def preview_role_edit(
    db: AsyncSession,
    registry: Registry,
    org_id: uuid.UUID,
    role_id: uuid.UUID,
    permissions: Collection[str],
    page: Pagination,
) -> Page[RolePreviewItem]:
    """What each current holder of a custom role would gain and lose.

    Holders are the active members who hold the role now, directly or
    through a group; a holder whose other roles cover the change gets two
    empty lists. Nothing is written.

    Args:
        db: The request's session, bound to the organization; only reads.
        registry: The app's registry.
        org_id: The organization.
        role_id: The role.
        permissions: The proposed ticked names.
        page: The route's pagination over the holders.

    Returns:
        One page of holders, newest membership first.

    Raises:
        UnknownPermissionError: A name is no declared organization permission.
        RoleNotFoundError: No role of the organization has the id.
        BuiltinRoleImmutableError: A default role.
    """
    proposed = permissions_of(
        registry, None, check_known_permissions(registry, permissions)
    )
    roles = {role.id: role for role in await crud.get_roles(db, org_id)}
    role = roles.get(role_id)
    if role is None:
        raise RoleNotFoundError
    if role.builtin_key is not None:
        raise BuiltinRoleImmutableError
    memberships, next_cursor = await crud.list_role_holders(db, org_id, role_id, page)
    user_ids = [membership.user_id for membership in memberships]
    held = await crud.active_role_ids_of_users(db, org_id, user_ids)
    users = await crud.get_users(db, user_ids)
    items = []
    for user_id in user_ids:
        before: set[str] = set()
        after: set[str] = set()
        for held_id in held[user_id]:
            current = role_permissions(registry, roles[held_id])
            before |= current
            after |= proposed if held_id == role_id else current
        items.append(
            RolePreviewItem(
                user_id=user_id,
                username=users[user_id].username,
                display_name=users[user_id].display_name,
                gained=sorted(after - before),
                lost=sorted(before - after),
            )
        )
    return Page(items=items, next_cursor=next_cursor)


async def _check_new_limit(
    db: AsyncSession, role: OrganizationRole, max_holders: int | None
) -> None:
    """Refuse a holder limit the role's assignments already break."""
    if max_holders is None:
        return
    if await crud.count_open_assignments(db, role.org_id, role.id, PrincipalType.GROUP):
        raise RoleAssignedToGroupError
    if (
        await crud.count_open_assignments(db, role.org_id, role.id, PrincipalType.USER)
        > max_holders
    ):
        raise HoldersExceedLimitError


async def _flush_role(db: AsyncSession, role: OrganizationRole) -> None:
    """Write the role and its permission rows; a taken name is a 409."""
    db.add(role)
    try:
        await db.flush()
    except IntegrityError as exc:
        if constraint_name(exc) != ROLE_NAME_INDEX:
            raise
        raise RoleNameTakenError from None


async def _record_change(
    db: AsyncSession,
    role: OrganizationRole,
    action: RoleChangeAction,
    *,
    actor_id: uuid.UUID,
    diff: dict[str, object],
    reason: str | None,
    ip_address: str | None,
) -> None:
    """Write the history row and the audit event of a custom-role change.

    The free text (names, description, reason) stays in `org_role_changes`;
    the audit event carries ids and permission names only.
    """
    await crud.add_rows(
        db,
        OrgRoleChange(
            org_id=role.org_id,
            role_id=role.id,
            action=action,
            changed_by=actor_id,
            diff=diff,
            reason=reason,
        ),
    )
    details: dict[str, AuditValue] = {"role_id": str(role.id)}
    for key in ("permissions_added", "permissions_removed"):
        names = diff.get(key)
        if isinstance(names, list) and names:
            details[key] = ",".join(str(name) for name in names)
    if "max_holders" in diff:
        details["max_holders"] = role.max_holders
    event = {
        RoleChangeAction.CREATED: AuditEventType.ROLE_CREATED,
        RoleChangeAction.UPDATED: AuditEventType.ROLE_UPDATED,
        RoleChangeAction.DELETED: AuditEventType.ROLE_DELETED,
    }[action]
    await audit(
        db,
        event,
        actor_id=actor_id,
        org_id=role.org_id,
        details=details,
        ip_address=ip_address,
    )
