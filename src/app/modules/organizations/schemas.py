"""Request and response models of the organizations module."""

import unicodedata
import uuid
from datetime import datetime
from enum import StrEnum
from typing import Annotated, Self

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    StringConstraints,
    model_validator,
)

from app.core import REASON_MAX_LENGTH, OrgRole
from app.modules.organizations.models import (
    DESCRIPTION_MAX_LENGTH,
    NAME_MAX_LENGTH,
    PERMISSION_MAX_LENGTH,
    PrincipalType,
    RoleChangeAction,
)
from app.modules.permissions.schemas import AssignmentStatus
from app.modules.users.schemas import NormalizedEmail

# Tokens are 43 characters (`secrets.token_urlsafe(32)`); the bound only
# keeps junk out.
TOKEN_MAX_LENGTH = 256
# A role ticks each declared permission at most once; the bound keeps a
# request small, far above what the modules declare.
PERMISSIONS_PER_REQUEST_MAX = 500
MAX_HOLDERS_LIMIT = 10_000

# Line breaks and tabs may structure a reason; no other control character
# belongs in free text.
_REASON_ALLOWED_CONTROLS = frozenset({"\t", "\n", "\r"})


def _reject_control_chars(value: str) -> str:
    """Refuse control characters and lone surrogates in a name.

    PostgreSQL cannot store NUL, so it would reach the database as a 500.
    """
    if any(unicodedata.category(ch) in {"Cc", "Cs"} for ch in value):
        raise ValueError("Must not contain control characters")
    return value


def _reject_control_chars_but_breaks(value: str) -> str:
    """`_reject_control_chars` for free text: tabs and line breaks pass."""
    if any(
        unicodedata.category(ch) in {"Cc", "Cs"} and ch not in _REASON_ALLOWED_CONTROLS
        for ch in value
    ):
        raise ValueError("Must not contain control characters")
    return value


def _strip_and_require_text(value: str) -> str:
    """Strip surrounding whitespace; a name of whitespace only is refused."""
    stripped = value.strip()
    if not stripped:
        raise ValueError("Must not be blank")
    return stripped


# The bounds apply to the raw input, as the OpenAPI schema states them;
# stripping comes after, so a stored name is never longer than the input.
OrganizationName = Annotated[
    str,
    StringConstraints(min_length=1, max_length=NAME_MAX_LENGTH),
    AfterValidator(_strip_and_require_text),
    AfterValidator(_reject_control_chars),
]
Reason = Annotated[
    str,
    StringConstraints(max_length=REASON_MAX_LENGTH),
    AfterValidator(_reject_control_chars_but_breaks),
]
Description = Annotated[
    str,
    StringConstraints(max_length=DESCRIPTION_MAX_LENGTH),
    AfterValidator(_reject_control_chars_but_breaks),
]
PermissionName = Annotated[
    str,
    StringConstraints(min_length=1, max_length=PERMISSION_MAX_LENGTH),
    AfterValidator(_reject_control_chars),
]
PermissionList = Annotated[
    list[PermissionName], Field(max_length=PERMISSIONS_PER_REQUEST_MAX)
]


def _refuse_null(model: BaseModel, *fields: str) -> None:
    """In a PATCH body, these fields may be left out but not set to `null`."""
    for name in fields:
        if name in model.model_fields_set and getattr(model, name) is None:
            raise ValueError(f"{name} must not be null")


class CreateOrganizationRequest(BaseModel):
    """Found an organization; the caller becomes its owner."""

    model_config = ConfigDict(extra="forbid")

    name: OrganizationName


class UpdateOrganizationRequest(BaseModel):
    """Rename the organization."""

    model_config = ConfigDict(extra="forbid")

    name: OrganizationName


# The fields the admin list sorts by (`crud.ADMIN_ORGANIZATION_SORT_COLUMNS`).
ADMIN_ORGANIZATION_SORT_FIELDS = ("name", "created_at")


class OrganizationResponse(BaseModel):
    """An organization."""

    id: uuid.UUID
    name: str
    created_at: datetime
    updated_at: datetime


class MyOrganizationResponse(BaseModel):
    """An organization the caller is a member of."""

    id: uuid.UUID
    name: str
    joined_at: datetime
    member_until: datetime | None = Field(
        description="`null`: until the caller leaves."
    )


class RoleResponse(BaseModel):
    """A role of the organization and what it holds."""

    id: uuid.UUID
    key: OrgRole | None = Field(
        description="The default role's key; `null` for custom roles."
    )
    name: str
    description: str | None
    builtin: bool
    max_holders: int | None = Field(
        description="How many members may hold the role at once; `null`: unlimited."
    )
    permissions: list[str] = Field(
        description="Every organization permission the role holds, with implications."
    )
    ticked_permissions: list[str] | None = Field(
        description=(
            "The permissions ticked for a custom role, without implications: the "
            "list to edit and send back. `null` for default roles."
        )
    )


class RoleChangeResponse(BaseModel):
    """One change of a custom role, for its history."""

    id: uuid.UUID
    action: RoleChangeAction
    changed_by: uuid.UUID
    diff: dict[str, JsonValue] = Field(
        description=(
            "`{field: [old, new]}` for `name`, `description`, `max_holders` and "
            "`deleted_at`, and the sorted lists `permissions_added` and "
            "`permissions_removed`."
        )
    )
    reason: str | None
    created_at: datetime


class CreateRoleRequest(BaseModel):
    """Create a custom role of the organization."""

    model_config = ConfigDict(extra="forbid")

    name: OrganizationName = Field(
        description="Unique in the organization regardless of case, default roles too."
    )
    description: Description | None = None
    max_holders: int | None = Field(
        default=None,
        ge=1,
        le=MAX_HOLDERS_LIMIT,
        description="How many members may hold it at once; `null`: unlimited.",
    )
    permissions: PermissionList = Field(
        default_factory=list,
        description="Organization permissions to tick; implications follow.",
    )
    reason: Reason | None = Field(
        default=None, description="Why; kept in the role's history."
    )


class UpdateRoleRequest(BaseModel):
    """Change a custom role; a field left out stays as it is."""

    model_config = ConfigDict(extra="forbid")

    name: OrganizationName | None = None
    description: Description | None = Field(
        default=None, description="`null` removes the description."
    )
    max_holders: int | None = Field(
        default=None,
        ge=1,
        le=MAX_HOLDERS_LIMIT,
        description="`null` removes the limit.",
    )
    permissions: PermissionList | None = Field(
        default=None, description="The full new list of ticked permissions."
    )
    reason: Reason | None = Field(
        default=None, description="Why; kept in the role's history."
    )

    @model_validator(mode="after")
    def _no_null_name_or_permissions(self) -> Self:
        _refuse_null(self, "name", "permissions")
        return self


class PreviewRoleRequest(BaseModel):
    """A proposed list of ticked permissions for a custom role."""

    model_config = ConfigDict(extra="forbid")

    permissions: PermissionList


class RolePreviewItem(BaseModel):
    """What one holder of the role would gain and lose with the proposed list."""

    user_id: uuid.UUID
    username: str
    display_name: str | None
    gained: list[str] = Field(description="Permissions the member would gain.")
    lost: list[str] = Field(description="Permissions the member would lose.")


class TransferRoleRequest(BaseModel):
    """Hand a role over from one member to another."""

    model_config = ConfigDict(extra="forbid")

    from_user_id: uuid.UUID = Field(description="The member who holds the role.")
    to_user_id: uuid.UUID = Field(description="The member who gets it.")
    at: AwareDatetime | None = Field(
        default=None, description="When; empty or in the past means now."
    )
    reason: Reason | None = Field(
        default=None, description="Why; the receiver's grant reason."
    )


class MemberResponse(BaseModel):
    """An active member with their effective roles and their groups."""

    user_id: uuid.UUID
    username: str
    display_name: str | None
    joined_at: datetime
    member_until: datetime | None = Field(
        description="`null`: until the member leaves."
    )
    roles: list[uuid.UUID] = Field(
        description="Ids of the roles held now, directly or through a group."
    )
    groups: list[uuid.UUID] = Field(description="Ids of the member's active groups.")


class MyPermissionsResponse(BaseModel):
    """The caller's roles, groups and permissions in the organization right now."""

    roles: list[uuid.UUID] = Field(
        description="Roles held now, directly or through a group."
    )
    groups: list[uuid.UUID] = Field(description="The caller's active groups.")
    permissions: list[str] = Field(
        description="Every organization permission held, implications included."
    )


class CreateRoleAssignmentRequest(BaseModel):
    """Give a member or a group a role of the organization for a time range."""

    model_config = ConfigDict(extra="forbid")

    user_id: uuid.UUID | None = Field(
        default=None, description="The member; exactly one of `user_id` and `group_id`."
    )
    group_id: uuid.UUID | None = Field(
        default=None, description="The group; exactly one of `user_id` and `group_id`."
    )
    role_id: uuid.UUID
    starts_at: AwareDatetime | None = Field(
        default=None, description="Start of the role; empty or in the past means now."
    )
    ends_at: AwareDatetime | None = Field(
        default=None, description="End of the role; empty means until revoked."
    )
    reason: Reason | None = Field(
        default=None, description="Why the role is assigned; shown in the history."
    )

    @model_validator(mode="after")
    def _one_principal(self) -> Self:
        if (self.user_id is None) == (self.group_id is None):
            raise ValueError("Give exactly one of user_id and group_id")
        return self


class RevokeRequest(BaseModel):
    """End something now, with an optional reason for the history."""

    model_config = ConfigDict(extra="forbid")

    reason: Reason | None = Field(default=None, description="Shown in the history.")


class RoleAssignmentResponse(BaseModel):
    """One role of one member or group, with its history columns."""

    id: uuid.UUID
    role_id: uuid.UUID
    principal_type: PrincipalType
    user_id: uuid.UUID | None = Field(description="The member; `null` for a group.")
    group_id: uuid.UUID | None = Field(description="The group; `null` for a member.")
    status: AssignmentStatus
    starts_at: datetime
    ends_at: datetime | None = Field(description="`null`: until revoked.")
    granted_by: uuid.UUID | None
    grant_reason: str | None
    created_at: datetime
    revoked_at: datetime | None
    revoked_by: uuid.UUID | None
    revoke_reason: str | None


class RoleTransferResponse(BaseModel):
    """The giver's assignment, ended at the transfer, and the receiver's new one."""

    ended: RoleAssignmentResponse
    started: RoleAssignmentResponse


class CreateGroupRequest(BaseModel):
    """Create a group of the organization's members."""

    model_config = ConfigDict(extra="forbid")

    name: OrganizationName = Field(
        description="Unique in the organization regardless of case."
    )
    description: Description | None = None


class UpdateGroupRequest(BaseModel):
    """Rename a group or change its description; a field left out stays."""

    model_config = ConfigDict(extra="forbid")

    name: OrganizationName | None = None
    description: Description | None = Field(
        default=None, description="`null` removes the description."
    )

    @model_validator(mode="after")
    def _no_null_name(self) -> Self:
        _refuse_null(self, "name")
        return self


class GroupResponse(BaseModel):
    """A group of the organization."""

    id: uuid.UUID
    name: str
    description: str | None
    created_at: datetime
    updated_at: datetime


class AddGroupMemberRequest(BaseModel):
    """Put a member of the organization into the group for a time range."""

    model_config = ConfigDict(extra="forbid")

    user_id: uuid.UUID
    starts_at: AwareDatetime | None = Field(
        default=None, description="Empty or in the past means now."
    )
    ends_at: AwareDatetime | None = Field(
        default=None, description="Empty means until removed."
    )


class GroupMemberResponse(BaseModel):
    """One member's place in a group, with its history columns.

    `status` is `revoked` once the member was removed.
    """

    id: uuid.UUID
    group_id: uuid.UUID
    user_id: uuid.UUID
    status: AssignmentStatus
    starts_at: datetime
    ends_at: datetime | None = Field(description="`null`: until removed.")
    added_by: uuid.UUID | None
    created_at: datetime
    removed_at: datetime | None
    removed_by: uuid.UUID | None
    remove_reason: str | None = Field(
        description="`membership_ended` or `group_deleted` when the system removed it."
    )


class PermissionSourceKind(StrEnum):
    """Where a held permission comes from."""

    ROLE = "role"
    GROUP_ROLE = "group_role"
    OWNERSHIP = "ownership"


class PermissionSource(BaseModel):
    """One reason a member holds a permission."""

    kind: PermissionSourceKind = Field(
        description="`role`: a role assigned to the member; `group_role`: a role "
        "assigned to one of the member's groups; `ownership`: the owner role, "
        "which holds every organization permission."
    )
    role_id: uuid.UUID
    group_id: uuid.UUID | None = Field(description="The group, for `group_role`.")
    via: list[str] = Field(
        description="The role's own permissions that give it: the permission itself, "
        "or one that implies it (its `.own` variant included). Empty for `ownership`."
    )


class PermissionExplanation(BaseModel):
    """Whether a member holds a permission, and every source of it."""

    user_id: uuid.UUID
    permission: str
    granted: bool
    sources: list[PermissionSource]


class CreateInvitationRequest(BaseModel):
    """Invite an address into the organization with one role."""

    model_config = ConfigDict(extra="forbid")

    email: NormalizedEmail
    role_id: uuid.UUID = Field(description="Any role of the organization but owner.")


class InvitationTokenRequest(BaseModel):
    """The token from the invitation link."""

    model_config = ConfigDict(extra="forbid")

    token: str = Field(min_length=1, max_length=TOKEN_MAX_LENGTH)


class InvitationStatus(StrEnum):
    """Where an invitation stands."""

    PENDING = "pending"
    EXPIRED = "expired"
    ACCEPTED = "accepted"
    DECLINED = "declined"
    REVOKED = "revoked"
    SUPERSEDED = "superseded"


class InvitationResponse(BaseModel):
    """An invitation as the organization sees it."""

    id: uuid.UUID
    email: str
    role_id: uuid.UUID
    status: InvitationStatus
    invited_by: uuid.UUID | None
    created_at: datetime
    expires_at: datetime
    ended_at: datetime | None
    ended_by: uuid.UUID | None


class InvitationOrganization(BaseModel):
    """The organization an invitation is for."""

    id: uuid.UUID
    name: str


class InvitationRole(BaseModel):
    """The role an invitation gives."""

    id: uuid.UUID
    key: OrgRole | None = Field(
        description="The default role's key; `null` for custom roles."
    )
    name: str


class InvitationInviter(BaseModel):
    """Who sent an invitation."""

    username: str
    display_name: str | None


class InvitationDetailsResponse(BaseModel):
    """An invitation as the invited person sees it."""

    id: uuid.UUID
    email: str = Field(description="The invited address; only this account may accept.")
    organization: InvitationOrganization
    role: InvitationRole
    invited_by: InvitationInviter | None = Field(
        description="`null` when the inviting account is gone."
    )
    expires_at: datetime
