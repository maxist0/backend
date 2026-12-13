"""Request and response models of the organizations module."""

import unicodedata
import uuid
from datetime import datetime
from typing import Annotated

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
)

from app.core import REASON_MAX_LENGTH, OrgRole
from app.modules.organizations.models import NAME_MAX_LENGTH
from app.modules.permissions.schemas import AssignmentStatus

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


OrganizationName = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=NAME_MAX_LENGTH),
    AfterValidator(_reject_control_chars),
]
Reason = Annotated[
    str,
    StringConstraints(max_length=REASON_MAX_LENGTH),
    AfterValidator(_reject_control_chars_but_breaks),
]


class CreateOrganizationRequest(BaseModel):
    """Found an organization; the caller becomes its owner."""

    model_config = ConfigDict(extra="forbid")

    name: OrganizationName


class UpdateOrganizationRequest(BaseModel):
    """Rename the organization."""

    model_config = ConfigDict(extra="forbid")

    name: OrganizationName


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
    permissions: list[str] = Field(
        description="Every organization permission the role holds, with implications."
    )


class MemberResponse(BaseModel):
    """An active member with their active roles."""

    user_id: uuid.UUID
    username: str
    display_name: str | None
    joined_at: datetime
    member_until: datetime | None = Field(
        description="`null`: until the member leaves."
    )
    roles: list[uuid.UUID] = Field(description="Ids of the member's active roles.")


class MyPermissionsResponse(BaseModel):
    """The caller's roles and permissions in the organization right now."""

    roles: list[uuid.UUID]
    permissions: list[str] = Field(
        description="Every organization permission held, implications included."
    )


class CreateRoleAssignmentRequest(BaseModel):
    """Give a member a role of the organization for a time range."""

    model_config = ConfigDict(extra="forbid")

    user_id: uuid.UUID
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


class RevokeRequest(BaseModel):
    """End something now, with an optional reason for the history."""

    model_config = ConfigDict(extra="forbid")

    reason: Reason | None = Field(default=None, description="Shown in the history.")


class RoleAssignmentResponse(BaseModel):
    """One role of one member, with its history columns."""

    id: uuid.UUID
    role_id: uuid.UUID
    user_id: uuid.UUID
    status: AssignmentStatus
    starts_at: datetime
    ends_at: datetime | None = Field(description="`null`: until revoked.")
    granted_by: uuid.UUID | None
    grant_reason: str | None
    created_at: datetime
    revoked_at: datetime | None
    revoked_by: uuid.UUID | None
    revoke_reason: str | None
