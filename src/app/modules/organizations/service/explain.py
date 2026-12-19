"""Where a member's organization permission comes from.

See documentation/organizations.md#explaining-a-permission.
"""

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.core import OWN_SUFFIX, OrgRole, Registry
from app.modules.organizations import crud
from app.modules.organizations.errors import MemberNotFoundError
from app.modules.organizations.models import OrganizationRole
from app.modules.organizations.schemas import (
    PermissionExplanation,
    PermissionSource,
    PermissionSourceKind,
)
from app.modules.organizations.service._shared import (
    check_known_permissions,
    role_permissions,
)


def base_permissions(registry: Registry, role: OrganizationRole) -> frozenset[str]:
    """What a role holds before implications: the names a closure starts from.

    A custom role's ticked names the registry knows; for a default role the
    declarations that name it (`default_roles`, and the `.own` variants of
    `default_roles_own`).
    """
    if role.builtin_key is None:
        return frozenset(
            row.permission
            for row in role.permission_rows
            if (declared := registry.permissions.get(row.permission)) is not None
            and declared.scope == "organization"
        )
    key = role.builtin_key.value
    names: set[str] = set()
    for name, declared in registry.permissions.items():
        if declared.scope != "organization":
            continue
        if key in declared.default_roles:
            names.add(name)
        if key in declared.default_roles_own:
            names.add(f"{name}{OWN_SUFFIX}")
    return frozenset(names)


def role_source(
    registry: Registry,
    role: OrganizationRole,
    group_id: uuid.UUID | None,
    permission: str,
) -> PermissionSource | None:
    """How one held role gives `permission`, or None if it does not."""
    if role.builtin_key is OrgRole.OWNER:
        return PermissionSource(
            kind=PermissionSourceKind.OWNERSHIP, role_id=role.id, group_id=None, via=[]
        )
    if permission not in role_permissions(registry, role):
        return None
    via = sorted(
        name
        for name in base_permissions(registry, role)
        if permission in registry.permission_closure[name]
    )
    return PermissionSource(
        kind=PermissionSourceKind.GROUP_ROLE
        if group_id is not None
        else PermissionSourceKind.ROLE,
        role_id=role.id,
        group_id=group_id,
        via=via,
    )


async def explain_permission(
    db: AsyncSession,
    registry: Registry,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    permission: str,
) -> PermissionExplanation:
    """Every source of `permission` for an active member, now.

    Args:
        db: The request's session, bound to the organization; only reads.
        registry: The app's registry.
        org_id: The organization.
        user_id: The member.
        permission: A declared organization permission.

    Returns:
        Whether the member holds it, and each role that gives it, directly,
        through a group, or as the owner role.

    Raises:
        UnknownPermissionError: Not a declared organization permission.
        MemberNotFoundError: The user is no active member.
    """
    check_known_permissions(registry, [permission])
    if await crud.get_active_membership(db, org_id, user_id) is None:
        raise MemberNotFoundError
    roles = {role.id: role for role in await crud.get_roles(db, org_id)}
    sources: list[PermissionSource] = []
    for held in await crud.role_sources_of_user(db, org_id, user_id):
        role = roles.get(held.role_id)
        if role is None:
            continue
        source = role_source(registry, role, held.group_id, permission)
        if source is not None and source not in sources:
            sources.append(source)
    sources.sort(key=lambda s: (s.kind.value, str(s.role_id), str(s.group_id)))
    return PermissionExplanation(
        user_id=user_id,
        permission=permission,
        granted=bool(sources),
        sources=sources,
    )
