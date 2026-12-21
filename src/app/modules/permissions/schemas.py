"""Request and response models of the permissions admin API."""

import uuid
from datetime import datetime
from enum import StrEnum

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from app.core import REASON_MAX_LENGTH, PlatformRole

Reason = str | None


class AssignmentStatus(StrEnum):
    """Where an assignment stands now."""

    SCHEDULED = "scheduled"
    ACTIVE = "active"
    ENDED = "ended"
    REVOKED = "revoked"


class GrantablePlatformRole(StrEnum):
    """The platform roles the admin API grants; `superadmin` is CLI-only."""

    ADMIN = PlatformRole.ADMIN.value
    SUPPORT = PlatformRole.SUPPORT.value


class CreatePlatformRoleAssignmentRequest(BaseModel):
    """Give a user a platform role for a time range."""

    model_config = ConfigDict(extra="forbid")

    user_id: uuid.UUID
    role: GrantablePlatformRole = Field(
        description="`admin` or `support`. `superadmin` is granted and revoked "
        "only with the command line (`superadmin set|unset`)."
    )
    starts_at: AwareDatetime | None = Field(
        default=None,
        description="Start of the role; empty or in the past means now.",
    )
    ends_at: AwareDatetime | None = Field(
        default=None,
        description="End of the role; empty means until revoked.",
    )
    reason: Reason = Field(
        default=None,
        max_length=REASON_MAX_LENGTH,
        description="Why the role is granted; shown in the history.",
    )


class RevokePlatformRoleAssignmentRequest(BaseModel):
    """End an assignment now, or cancel a scheduled one."""

    model_config = ConfigDict(extra="forbid")

    reason: Reason = Field(
        default=None,
        max_length=REASON_MAX_LENGTH,
        description="Why the role is revoked; shown in the history.",
    )


class AssignmentUser(BaseModel):
    """The account an assignment names, as the admin list shows it."""

    id: uuid.UUID
    username: str
    display_name: str | None
    email: str = Field(description="The account's email, shown under its name.")


class PlatformRoleAssignmentResponse(BaseModel):
    """One platform role of one user, with its history columns."""

    id: uuid.UUID
    user_id: uuid.UUID
    role: PlatformRole
    status: AssignmentStatus
    starts_at: datetime
    ends_at: datetime | None = Field(description="`null`: until revoked.")
    granted_by: uuid.UUID | None = Field(
        description="`null`: granted from the command line."
    )
    grant_reason: str | None
    created_at: datetime
    revoked_at: datetime | None
    revoked_by: uuid.UUID | None
    revoke_reason: str | None
    user: AssignmentUser = Field(description="The account that holds the role.")
    granted_by_user: AssignmentUser | None = Field(
        description="Who granted it; `null`: granted from the command line, "
        "or the account no longer exists."
    )
    revoked_by_user: AssignmentUser | None = Field(
        description="Who revoked it; `null`: not revoked, revoked from the "
        "command line, or the account no longer exists."
    )


class MyPlatformAccessResponse(BaseModel):
    """The caller's platform roles and permissions right now."""

    roles: list[PlatformRole]
    permissions: list[str] = Field(
        description="Every platform permission held, implications included."
    )


class CataloguePermission(BaseModel):
    """One permission as the role matrix shows it."""

    name: str = Field(description="Stable key, `<module>:<resource>.<action>`.")
    action: str
    description: str = Field(description="English fallback of the translation.")
    implies: list[str]
    own: bool = Field(description="Also grantable limited to own objects.")
    sensitive: bool
    roles: list[str] = Field(description="Default roles that hold it.")
    roles_own: list[str] = Field(description="Default roles that hold only `.own`.")


class CatalogueResource(BaseModel):
    """The permissions of one resource of a module."""

    resource: str
    permissions: list[CataloguePermission]


class CatalogueModule(BaseModel):
    """The permissions of one module, by resource."""

    module: str
    resources: list[CatalogueResource]


class PermissionCatalogueResponse(BaseModel):
    """Every permission of a scope, grouped by module and resource."""

    roles: list[str] = Field(description="The roles of the scope, in order.")
    modules: list[CatalogueModule]
