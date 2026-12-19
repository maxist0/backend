"""The organization's roles, the catalogue for the role matrix, the name report."""

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.core import Page, Pagination, Registry, get_logger
from app.modules.organizations import crud
from app.modules.organizations.errors import RoleNotFoundError
from app.modules.organizations.models import OrganizationRole
from app.modules.organizations.schemas import RoleChangeResponse, RoleResponse
from app.modules.organizations.service._shared import role_permissions
from app.modules.permissions import service as permissions_service
from app.modules.permissions.schemas import PermissionCatalogueResponse

logger = get_logger(__name__)


def role_response(registry: Registry, role: OrganizationRole) -> RoleResponse:
    """The API view of a role with everything it holds."""
    return RoleResponse(
        id=role.id,
        key=role.builtin_key,
        name=role.name,
        description=role.description,
        builtin=role.builtin_key is not None,
        max_holders=role.max_holders,
        permissions=sorted(role_permissions(registry, role)),
        ticked_permissions=None
        if role.builtin_key is not None
        else [
            row.permission
            for row in role.permission_rows
            # A name no module declares any more is ignored by the resolution;
            # sent back, it would be refused as `unknown_permission`.
            if (declared := registry.permissions.get(row.permission)) is not None
            and declared.scope == "organization"
        ],
    )


async def list_roles(
    db: AsyncSession, registry: Registry, org_id: uuid.UUID
) -> list[RoleResponse]:
    """The organization's roles with what each holds, oldest first.

    Args:
        db: The request's session, bound to the organization.
        registry: The app's registry.
        org_id: The organization.

    Returns:
        The roles; the four default roles first.
    """
    return [role_response(registry, role) for role in await crud.get_roles(db, org_id)]


async def list_role_changes(
    db: AsyncSession, org_id: uuid.UUID, role_id: uuid.UUID, page: Pagination
) -> Page[RoleChangeResponse]:
    """One page of a role's history, newest first; deleted roles keep theirs.

    Default roles never change, so their history is empty.

    Args:
        db: The request's session, bound to the organization.
        org_id: The organization.
        role_id: The role.
        page: The route's pagination.

    Returns:
        The page.

    Raises:
        RoleNotFoundError: The organization never had a role with the id.
    """
    if not await crud.role_existed(db, org_id, role_id):
        raise RoleNotFoundError
    rows, next_cursor = await crud.list_role_changes(db, org_id, role_id, page)
    return Page(
        items=[
            # Validated, so the stored JSONB is checked against `JsonValue`.
            RoleChangeResponse.model_validate(
                {
                    "id": row.id,
                    "action": row.action,
                    "changed_by": row.changed_by,
                    "diff": row.diff,
                    "reason": row.reason,
                    "created_at": row.created_at,
                }
            )
            for row in rows
        ],
        next_cursor=next_cursor,
    )


def catalogue(registry: Registry) -> PermissionCatalogueResponse:
    """Every organization permission of the switched-on modules, for a role matrix."""
    return permissions_service.permission_catalogue(registry, "organization")


async def report_unknown_permissions(db: AsyncSession, registry: Registry) -> list[str]:
    """Log the permission names custom roles tick that no module declares any more.

    Resolution ignores them, so a role silently holds less; the warning
    tells the operator to rename them (`crud.rename_permission_statements`)
    or to untick them. Runs once at API startup. See
    documentation/organizations.md#stored-names-the-registry-no-longer-knows.

    Args:
        db: A session of its own; only reads.
        registry: The app's registry.

    Returns:
        The unknown names, sorted.
    """
    unknown = [
        name
        for name in await crud.stored_permission_names(db)
        if (declared := registry.permissions.get(name)) is None
        or declared.scope != "organization"
    ]
    if unknown:
        logger.warning(
            "organizations.unknown_permissions", names=unknown, count=len(unknown)
        )
    return unknown
