"""Use cases of the permissions admin API: platform roles and the catalogue.

The table, the resolution and the audit events are core
(`app.core.permissions`); this module adds the rules of who may grant what
to whom. See documentation/permissions.md#platform-roles.
"""

import uuid
from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from app.core import (
    OWN_SUFFIX,
    SYSTEM_ACTOR,
    Actor,
    ActorType,
    EntityLabel,
    OrgRole,
    Page,
    Pagination,
    PermissionScope,
    PlatformRole,
    PlatformRoleAssignment,
    Registry,
    database_now,
    flag_enabled,
    get_logger,
    grant_platform_role,
    lock_open_assignments,
    platform_roles,
    revoke_platform_role,
)
from app.modules.permissions import crud
from app.modules.permissions.errors import (
    AssignmentNotFoundError,
    OwnPlatformRoleError,
    PlatformRoleNotEligibleError,
    SuperadminCliOnlyError,
    UserNotFoundError,
)
from app.modules.permissions.schemas import (
    AssignmentStatus,
    AssignmentUser,
    CatalogueModule,
    CataloguePermission,
    CatalogueResource,
    CreatePlatformRoleAssignmentRequest,
    MyPlatformAccessResponse,
    PermissionCatalogueResponse,
    PlatformRoleAssignmentResponse,
)
from app.modules.users import User
from app.modules.users import crud as users_crud

logger = get_logger(__name__)


async def my_platform_access(
    db: AsyncSession, registry: Registry, user_id: uuid.UUID
) -> MyPlatformAccessResponse:
    """The caller's active platform roles and what they hold.

    Args:
        db: The request's session.
        registry: The app's registry.
        user_id: The signed-in user.

    Returns:
        The roles and the permissions, sorted.
    """
    roles = await platform_roles(db, user_id)
    held: set[str] = set()
    for role in roles:
        held |= registry.platform_role_permissions[role]
    return MyPlatformAccessResponse(
        roles=[role for role in PlatformRole if role in roles],
        permissions=sorted(held),
    )


def permission_catalogue(
    registry: Registry, scope: PermissionScope
) -> PermissionCatalogueResponse:
    """Every permission of `scope` of the switched-on modules, for a role matrix.

    Args:
        registry: The app's registry.
        scope: `platform` or `organization`.

    Returns:
        The permissions grouped by module and resource; the generated
        `.own` variants appear as `own` and `roles_own` of their base.
    """
    by_role: Mapping[PlatformRole, frozenset[str]] | Mapping[OrgRole, frozenset[str]]
    if scope == "platform":
        by_role, order = registry.platform_role_permissions, tuple(PlatformRole)
    else:
        by_role, order = registry.org_role_permissions, tuple(OrgRole)
    held = {str(role): names for role, names in by_role.items()}
    roles = [str(role) for role in order]
    off = {
        module
        for flag, module in registry.kill_switches.items()
        if not flag_enabled(flag)
    }
    grouped: dict[str, dict[str, list[CataloguePermission]]] = defaultdict(
        lambda: defaultdict(list)
    )
    for name, permission in sorted(registry.permissions.items()):
        module, _, local = name.partition(":")
        if permission.scope != scope or module in off:
            continue
        resource, _, action = local.partition(".")
        base = registry.permissions.get(name.removesuffix(OWN_SUFFIX))
        if name.endswith(OWN_SUFFIX) and base is not None and base.own:
            continue  # shown as `own` and `roles_own` of its base
        own = f"{name}{OWN_SUFFIX}"
        grouped[module][resource].append(
            CataloguePermission(
                name=name,
                action=action,
                description=permission.description,
                implies=sorted(permission.implies),
                own=permission.own,
                sensitive=permission.sensitive,
                roles=[role for role in roles if name in held[role]],
                roles_own=[
                    role
                    for role in roles
                    if permission.own and own in held[role] and name not in held[role]
                ],
            )
        )
    order = [module.name for module in registry.modules]
    return PermissionCatalogueResponse(
        roles=roles,
        modules=[
            CatalogueModule(
                module=module,
                resources=[
                    CatalogueResource(resource=resource, permissions=entries)
                    for resource, entries in grouped[module].items()
                ],
            )
            for module in order
            if module in grouped
        ],
    )


async def list_assignments(
    db: AsyncSession,
    page: Pagination,
    *,
    user_id: uuid.UUID | None,
    role: PlatformRole | None,
    include_closed: bool,
) -> Page[PlatformRoleAssignmentResponse]:
    """One page of platform role assignments, newest first.

    Args:
        db: The request's session.
        page: The route's pagination.
        user_id: Only this user's assignments.
        role: Only this role.
        include_closed: Also revoked and ended ones (the history).

    Returns:
        The page.
    """
    rows, next_cursor = await crud.list_assignments(
        db, page, user_id=user_id, role=role, include_closed=include_closed
    )
    now = await database_now(db)
    users = await _users_of(db, rows)
    return Page(
        items=[_response(row, now, users) for row in rows], next_cursor=next_cursor
    )


async def get_assignment(
    db: AsyncSession, assignment_id: uuid.UUID
) -> PlatformRoleAssignmentResponse:
    """One platform role assignment in any state, as the list shows it.

    Raises:
        AssignmentNotFoundError: No assignment has this id.
    """
    row = await crud.get_assignment(db, assignment_id)
    if row is None:
        raise AssignmentNotFoundError("Platform role assignment not found")
    now = await database_now(db)
    users = await _users_of(db, [row])
    return _response(row, now, users)


async def grant(
    db: AsyncSession,
    actor_id: uuid.UUID,
    body: CreatePlatformRoleAssignmentRequest,
    ip_address: str | None,
) -> PlatformRoleAssignmentResponse:
    """Give a user a platform role; the user needs a second factor.

    Args:
        db: The request's session; committed here.
        actor_id: The signed-in admin.
        body: Who gets which role for which time range, and why.
        ip_address: Client IP, for the audit event.

    Returns:
        The new assignment.

    Raises:
        OwnPlatformRoleError: The admin names themselves.
        UserNotFoundError: No user has the id.
        PlatformRoleNotEligibleError: The account is inactive, unverified
            or has no second factor.
        InvalidValidityRangeError: The end is not after the start.
        PlatformRoleOverlapError: The user holds the role in that range.
    """
    if body.user_id == actor_id:
        raise OwnPlatformRoleError
    user = await _lock_eligible_user(db, body.user_id)
    assignment = await grant_platform_role(
        db,
        user_id=user.id,
        role=PlatformRole(body.role),
        actor=Actor(ActorType.ADMIN, actor_id),
        starts_at=body.starts_at,
        ends_at=body.ends_at,
        reason=body.reason,
        ip_address=ip_address,
    )
    response = _response(
        assignment, await database_now(db), await _users_of(db, [assignment])
    )
    await db.commit()
    _log_granted(assignment)
    return response


async def set_superadmin(
    db: AsyncSession, email: str, reason: str | None
) -> PlatformRoleAssignment:
    """Make the account with `email` a superadmin from now on (the CLI).

    Args:
        db: A session as the application role; committed here.
        email: The account's email address, any case.
        reason: Why, shown in the history.

    Returns:
        The new assignment.

    Raises:
        UserNotFoundError: No account has the address.
        PlatformRoleNotEligibleError: The account is inactive, unverified
            or has no second factor.
        PlatformRoleOverlapError: It is a superadmin already.
    """
    user_id = await _user_id_by_email(db, email)
    user = await _lock_eligible_user(db, user_id)
    assignment = await grant_platform_role(
        db,
        user_id=user.id,
        role=PlatformRole.SUPERADMIN,
        actor=SYSTEM_ACTOR,
        reason=reason,
    )
    await db.commit()
    _log_granted(assignment)
    return assignment


async def unset_superadmin(db: AsyncSession, email: str, reason: str | None) -> int:
    """End every active and scheduled superadmin role of an account (the CLI).

    Args:
        db: A session as the application role; committed here.
        email: The account's email address, any case.
        reason: Why, shown in the history.

    Returns:
        How many assignments were revoked; 0 if it held none.

    Raises:
        UserNotFoundError: No account has the address.
    """
    user_id = await _user_id_by_email(db, email)
    # Lock order: users before platform_role_assignments.
    await users_crud.lock_user(db, user_id)
    revoked = 0
    for assignment in await lock_open_assignments(db, user_id):
        if assignment.role is PlatformRole.SUPERADMIN:
            await revoke_platform_role(
                db, assignment, actor=SYSTEM_ACTOR, reason=reason
            )
            revoked += 1
    await db.commit()
    logger.info("permissions.superadmin_unset", user_id=str(user_id), revoked=revoked)
    return revoked


async def _user_id_by_email(db: AsyncSession, email: str) -> uuid.UUID:
    """The id of the account with `email` (stored lower case)."""
    user = await users_crud.get_user_by_email(db, email.strip().lower())
    if user is None:
        raise UserNotFoundError
    return user.id


async def _lock_eligible_user(db: AsyncSession, user_id: uuid.UUID) -> User:
    """Lock the user's row; refuse an account that may not hold a platform role.

    The lock serialises a grant against the removal of the last second
    factor (`users.service.remove_totp`) and against a second grant.
    """
    user = await users_crud.lock_and_get_user(db, user_id)
    if user is None:
        raise UserNotFoundError
    if not (
        user.is_active
        and user.is_email_verified
        and await users_crud.has_mfa(db, user.id)
    ):
        raise PlatformRoleNotEligibleError
    return user


def _log_granted(assignment: PlatformRoleAssignment) -> None:
    logger.info(
        "permissions.platform_role_granted",
        user_id=str(assignment.user_id),
        role=assignment.role.value,
        assignment_id=str(assignment.id),
    )


async def revoke(
    db: AsyncSession,
    actor_id: uuid.UUID,
    assignment_id: uuid.UUID,
    reason: str | None,
    ip_address: str | None,
) -> PlatformRoleAssignmentResponse:
    """End an assignment now, or cancel a scheduled one.

    Args:
        db: The request's session; committed here.
        actor_id: The signed-in admin.
        assignment_id: The assignment.
        reason: Why, shown in the history.
        ip_address: Client IP, for the audit event.

    Returns:
        The revoked assignment.

    Raises:
        AssignmentNotFoundError: Unknown, already revoked or ended.
        SuperadminCliOnlyError: A `superadmin` assignment; only the CLI
            revokes it.
        OwnPlatformRoleError: The assignment is the admin's own.
    """
    found_row = await crud.get_assignment_user_and_role(db, assignment_id)
    if found_row is None:
        raise AssignmentNotFoundError
    user_id, role = found_row
    # The role of a row never changes, so this needs no lock. The caller may
    # read every assignment, so the 403 before the 404 of a closed row tells
    # nothing new.
    if role is PlatformRole.SUPERADMIN:
        raise SuperadminCliOnlyError
    if user_id == actor_id:
        raise OwnPlatformRoleError
    # Lock order: users before platform_role_assignments.
    await users_crud.lock_user(db, user_id)
    found = await lock_open_assignments(db, user_id, assignment_id)
    if not found:
        raise AssignmentNotFoundError
    assignment = found[0]
    await revoke_platform_role(
        db,
        assignment,
        actor=Actor(ActorType.ADMIN, actor_id),
        reason=reason,
        ip_address=ip_address,
    )
    response = _response(
        assignment, await database_now(db), await _users_of(db, [assignment])
    )
    await db.commit()
    logger.info(
        "permissions.platform_role_revoked",
        user_id=str(user_id),
        assignment_id=str(assignment_id),
    )
    return response


async def _users_of(
    db: AsyncSession, rows: Sequence[PlatformRoleAssignment]
) -> dict[uuid.UUID, User]:
    """The accounts the rows name (holder, granter, revoker), in one query."""
    ids = {row.user_id for row in rows}
    ids |= {row.granted_by for row in rows if row.granted_by is not None}
    ids |= {row.revoked_by for row in rows if row.revoked_by is not None}
    return await crud.get_users(db, ids)


def _summary(user: User) -> AssignmentUser:
    return AssignmentUser(
        id=user.id,
        username=user.username,
        display_name=user.display_name,
        email=user.email,
    )


def _optional_summary(
    users: Mapping[uuid.UUID, User], user_id: uuid.UUID | None
) -> AssignmentUser | None:
    user = users.get(user_id) if user_id is not None else None
    return _summary(user) if user is not None else None


def _response(
    row: PlatformRoleAssignment, now: datetime, users: Mapping[uuid.UUID, User]
) -> PlatformRoleAssignmentResponse:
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
    return PlatformRoleAssignmentResponse(
        id=row.id,
        user_id=row.user_id,
        role=row.role,
        status=status,
        starts_at=start,
        ends_at=end,
        granted_by=row.granted_by,
        grant_reason=row.grant_reason,
        created_at=row.created_at,
        revoked_at=row.revoked_at,
        revoked_by=row.revoked_by,
        revoke_reason=row.revoke_reason,
        # The holder's account exists: accounts that could hold a role are
        # anonymised, never deleted (`PlatformRoleAssignment.user_id`).
        user=_summary(users[row.user_id]),
        granted_by_user=_optional_summary(users, row.granted_by),
        revoked_by_user=_optional_summary(users, row.revoked_by),
    )


async def assignment_labels(
    db: AsyncSession, ids: Sequence[str]
) -> Mapping[str, EntityLabel]:
    """The role of each existing platform role assignment in `ids`, as its label.

    Args:
        db: The request's session.
        ids: Assignment ids as strings; one that is not a UUID names nothing.

    Returns:
        The label of each assignment found, by its id in canonical form.
    """
    parsed: list[uuid.UUID] = []
    for value in ids:
        try:
            parsed.append(uuid.UUID(value))
        except ValueError:
            continue
    roles = await crud.get_assignment_roles(db, parsed)
    return {str(key): EntityLabel(role.value) for key, role in roles.items()}
