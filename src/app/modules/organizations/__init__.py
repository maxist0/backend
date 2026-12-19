"""The organizations module: organizations, memberships, roles, groups, assignments.

Routes under `/orgs` and `/invitations`; organization tables carry `org_id`
and are isolated by row-level security. Other modules guard their
organization routes with `require_org_permission` and use `OrgMember` for
the caller's context. See
documentation/organizations.md and ADR 0023.
"""

from app.core import AdminContribution, Module, Permission, RuntimeSetting, Subscription
from app.modules.organizations import models, service, tasks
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
MEMBER_READ = "organizations:member.read"
GROUP_READ = "organizations:group.read"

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
            name=MEMBER_READ,
            scope="organization",
            description="See the members and their roles",
            default_roles=("admin", "member"),
        ),
        Permission(
            name="organizations:member.remove",
            scope="organization",
            description="Remove members",
            implies=(MEMBER_READ,),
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
        Permission(
            name="organizations:member.invite",
            scope="organization",
            description="Invite people and see and revoke invitations",
            implies=(MEMBER_READ, ROLE_READ),
            default_roles=("admin",),
        ),
        Permission(
            name="organizations:role.manage",
            scope="organization",
            description="Create, edit and delete custom roles",
            implies=(ROLE_READ,),
            sensitive=True,
            default_roles=("admin",),
        ),
        Permission(
            name=GROUP_READ,
            scope="organization",
            description="See the groups and their members",
            default_roles=("admin", "member"),
        ),
        Permission(
            name="organizations:group.manage",
            scope="organization",
            description="Create, change and delete groups and their members",
            implies=(GROUP_READ,),
            sensitive=True,
            default_roles=("admin",),
        ),
    ),
    runtime_settings=(
        RuntimeSetting(
            name=service.INVITATION_DAYS,
            description="Days an invitation can be accepted",
            default=7,
            minimum=1,
            maximum=30,
        ),
        RuntimeSetting(
            name=service.OPEN_INVITATIONS_MAX,
            description="Open invitations an organization may have at once",
            default=100,
            minimum=1,
            maximum=10_000,
        ),
        RuntimeSetting(
            name=service.CUSTOM_ROLES_MAX,
            description="Custom roles an organization may have",
            default=50,
            minimum=1,
            maximum=1_000,
        ),
        RuntimeSetting(
            name=service.GROUPS_MAX,
            description="Groups an organization may have",
            default=100,
            minimum=1,
            maximum=10_000,
        ),
    ),
    tasks=tasks,
    topics=service.TOPICS,
    subscriptions=(
        Subscription(service.INVITATION_CREATED, tasks.send_invitation_task),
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
