"""The organizations module: organizations, memberships, roles and their assignments.

Routes under `/orgs`; organization tables carry `org_id` and are isolated by
row-level security. Other modules guard their organization routes with
`require_org_permission` and use `OrgMember` for the caller's context. See
documentation/organizations.md and ADR 0023.
"""

from app.core import AdminContribution, Module, Permission
from app.modules.organizations import models, service
from app.modules.organizations.admin import VIEWS
from app.modules.organizations.dependencies import (
    MemberOnly,
    OrgContext,
    OrgMember,
    require_org_permission,
)
from app.modules.organizations.errors import OrganizationNotFoundError
from app.modules.organizations.router import router

ROLE_READ = "organizations:role.read"

module = Module(
    name="organizations",
    router=router,
    models=models,
    audit_events=service.AuditEventType,
    permissions=(
        Permission(
            name="organizations:organization.update",
            scope="organization",
            description="Rename the organization",
            default_roles=("admin",),
        ),
        Permission(
            name="organizations:member.read",
            scope="organization",
            description="See the members and their roles",
            default_roles=("admin", "member"),
        ),
        Permission(
            name="organizations:member.remove",
            scope="organization",
            description="Remove members",
            implies=("organizations:member.read",),
            sensitive=True,
            default_roles=("admin",),
        ),
        Permission(
            name=ROLE_READ,
            scope="organization",
            description="See the roles, their assignments and the catalogue",
            default_roles=("admin", "member"),
        ),
        Permission(
            name="organizations:role.assign",
            scope="organization",
            description="Assign and revoke roles",
            implies=(ROLE_READ,),
            sensitive=True,
            default_roles=("admin",),
        ),
    ),
    admin=AdminContribution(views=VIEWS),
)

__all__ = [
    "MemberOnly",
    "OrgContext",
    "OrgMember",
    "OrganizationNotFoundError",
    "module",
    "require_org_permission",
]
