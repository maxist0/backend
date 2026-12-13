"""The organization's roles and the catalogue for the role matrix."""

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.core import Registry
from app.modules.organizations import crud
from app.modules.organizations.schemas import RoleResponse
from app.modules.organizations.service._shared import role_permissions
from app.modules.permissions import service as permissions_service
from app.modules.permissions.schemas import PermissionCatalogueResponse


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
    return [
        RoleResponse(
            id=role.id,
            key=role.builtin_key,
            name=role.name,
            description=role.description,
            builtin=role.builtin_key is not None,
            permissions=sorted(role_permissions(registry, role)),
        )
        for role in await crud.get_roles(db, org_id)
    ]


def catalogue(registry: Registry) -> PermissionCatalogueResponse:
    """Every organization permission of the switched-on modules, for a role matrix."""
    return permissions_service.permission_catalogue(registry, "organization")
