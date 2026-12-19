"""Tables of the organizations module.

`organizations` and `memberships` are the index for lookups across
organizations and carry no row-level security; every query on them filters
by the user. `invitations` is such an index too: it is read by token and by
address across organizations. The role and group tables belong to one
organization's inside and are isolated by row-level security on
`app.org_id` (`bind_org`). See documentation/organizations.md#tables.
"""

import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, TSTZRANGE, Range
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core import (
    REASON_MAX_LENGTH,
    Base,
    CreatedAt,
    OrgRole,
    Timestamps,
    UUIDPrimaryKey,
    value_enum,
)

NAME_MAX_LENGTH = 100
DESCRIPTION_MAX_LENGTH = 500
# Long enough for `<module>:<resource>.<action>.own`; the registry knows
# every valid name, so the bound only keeps junk out.
PERMISSION_MAX_LENGTH = 128
# The partial unique index that allows one open invitation per address and
# organization; a violation means a concurrent invitation to the address.
OPEN_INVITATION_INDEX = "uq_invitations_org_id_email_open"
# Role and group names are unique per organization regardless of case among
# the rows that are not deleted; a violation means the name is taken.
ROLE_NAME_INDEX = "uq_org_roles_org_id_lower_name"
GROUP_NAME_INDEX = "uq_org_groups_org_id_lower_name"


class PrincipalType(StrEnum):
    """Who a role assignment is for: one user, or every member of a group."""

    USER = "user"
    GROUP = "group"


class Organization(UUIDPrimaryKey, Timestamps, Base):
    """An organization: a customer's workspace."""

    __tablename__ = "organizations"
    __table_args__ = (
        CheckConstraint("length(btrim(name)) > 0", name="name_not_blank"),
    )

    name: Mapped[str] = mapped_column(String(NAME_MAX_LENGTH))
    # Who founded it; RESTRICT, because accounts are anonymised, not deleted.
    created_by: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), index=True
    )


class Membership(UUIDPrimaryKey, CreatedAt, Base):
    """A user belongs to an organization for a time range; grants nothing itself.

    Rows are never deleted: leaving or removal ends the range and fills the
    `ended_*` columns, so the table is the history.
    """

    __tablename__ = "memberships"
    __table_args__ = (
        CheckConstraint("NOT lower_inf(valid)", name="valid_has_start"),
        # "My organizations" and "members of an organization", paged by id.
        Index("ix_memberships_user_id_id", "user_id", "id"),
        Index("ix_memberships_org_id_id", "org_id", "id"),
    )

    org_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE")
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT")
    )
    # `[start, end)`; an open end lasts until the user leaves or is removed.
    valid: Mapped[Range[datetime]] = mapped_column(TSTZRANGE)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ended_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    end_reason: Mapped[str | None] = mapped_column(String(REASON_MAX_LENGTH))


class OrgRolePermission(UUIDPrimaryKey, CreatedAt, Base):
    """A permission ticked for a custom role; implications are not stored.

    The registry closes the set when it is resolved, and a name no module
    declares any more is ignored (documentation/organizations.md#custom-roles).
    """

    __tablename__ = "org_role_permissions"
    __table_args__ = (
        Index(
            "uq_org_role_permissions_role_id_permission",
            "role_id",
            "permission",
            unique=True,
        ),
    )

    org_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE"), index=True
    )
    role_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("org_roles.id", ondelete="CASCADE")
    )
    # Filtered by the stored-name report and the rename helper.
    permission: Mapped[str] = mapped_column(String(PERMISSION_MAX_LENGTH), index=True)


class OrganizationRole(UUIDPrimaryKey, CreatedAt, Base):
    """A role of one organization: one of the four default roles, or a custom one.

    Default rows are created with the organization and never change; what
    they hold comes from the module declarations (ADR 0022). A custom role
    holds the permissions ticked in `org_role_permissions`.
    """

    __tablename__ = "org_roles"

    org_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE"), index=True
    )
    builtin_key: Mapped[OrgRole | None] = mapped_column(value_enum(OrgRole, length=16))
    name: Mapped[str] = mapped_column(String(NAME_MAX_LENGTH))
    description: Mapped[str | None] = mapped_column(String(DESCRIPTION_MAX_LENGTH))
    # Empty: unlimited. Custom roles only.
    max_holders: Mapped[int | None] = mapped_column(Integer)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Loaded with every role, so what a custom role holds is never computed
    # without its ticked permissions: an empty set would pass every subset
    # check of the no-escalation rule.
    permission_rows: Mapped[list[OrgRolePermission]] = relationship(
        lazy="selectin",
        cascade="all, delete-orphan",
        order_by=OrgRolePermission.permission,
    )

    __table_args__ = (
        # One row per default role and organization; custom rows have no key.
        Index(
            "uq_org_roles_org_id_builtin_key",
            "org_id",
            "builtin_key",
            unique=True,
            postgresql_where="builtin_key IS NOT NULL",
        ),
        # Default rows count too, so a custom role cannot be called "admin".
        Index(
            ROLE_NAME_INDEX,
            org_id,
            func.lower(name),
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
        ),
        CheckConstraint(
            "max_holders IS NULL OR max_holders > 0", name="max_holders_positive"
        ),
    )


class RoleChangeAction(StrEnum):
    """What a change of a custom role did."""

    CREATED = "created"
    UPDATED = "updated"
    DELETED = "deleted"


class OrgRoleChange(UUIDPrimaryKey, CreatedAt, Base):
    """One change of a custom role: who, what (`diff`) and why.

    Rows never change: `app_rw` may only insert and read them.
    """

    __tablename__ = "org_role_changes"
    __table_args__ = (
        # A role's history, paged by id.
        Index("ix_org_role_changes_role_id_id", "role_id", "id"),
    )

    org_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE"), index=True
    )
    role_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("org_roles.id", ondelete="CASCADE")
    )
    action: Mapped[RoleChangeAction] = mapped_column(
        value_enum(RoleChangeAction, length=16)
    )
    changed_by: Mapped[uuid.UUID] = mapped_column(Uuid)
    # `{field: [old, new]}` for `name`, `description` and `max_holders`, and
    # the sorted lists `permissions_added` and `permissions_removed`.
    diff: Mapped[dict[str, object]] = mapped_column(JSONB)
    reason: Mapped[str | None] = mapped_column(String(REASON_MAX_LENGTH))


class OrgRoleAssignment(UUIDPrimaryKey, CreatedAt, Base):
    """A role of one organization for one principal and a time range.

    Rows are never deleted: revoking ends the range and fills the revoke
    columns, so the table is the history.
    """

    __tablename__ = "org_role_assignments"
    __table_args__ = (
        CheckConstraint("NOT lower_inf(valid)", name="valid_has_start"),
        Index(
            "ix_org_role_assignments_principal",
            "org_id",
            "principal_type",
            "principal_id",
        ),
    )

    org_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE")
    )
    role_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("org_roles.id", ondelete="CASCADE"), index=True
    )
    principal_type: Mapped[PrincipalType] = mapped_column(
        value_enum(PrincipalType, length=16)
    )
    # A user id for `user`, a group id for `group`; no foreign key, because
    # the type decides the table.
    principal_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    valid: Mapped[Range[datetime]] = mapped_column(TSTZRANGE)
    granted_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    grant_reason: Mapped[str | None] = mapped_column(String(REASON_MAX_LENGTH))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    revoke_reason: Mapped[str | None] = mapped_column(String(REASON_MAX_LENGTH))


class OrgGroup(UUIDPrimaryKey, Timestamps, Base):
    """A group of an organization's members; roles can be assigned to it.

    Deleting is a soft delete: it ends the member rows and revokes the
    group's role assignments, which stay as history.
    """

    __tablename__ = "org_groups"

    org_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE")
    )
    name: Mapped[str] = mapped_column(String(NAME_MAX_LENGTH))
    description: Mapped[str | None] = mapped_column(String(DESCRIPTION_MAX_LENGTH))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        # The organization's groups, paged by id.
        Index("ix_org_groups_org_id_id", "org_id", "id"),
        Index(
            GROUP_NAME_INDEX,
            org_id,
            func.lower(name),
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
        ),
    )


class OrgGroupMember(UUIDPrimaryKey, CreatedAt, Base):
    """A member of the organization belongs to a group for a time range.

    Rows are never deleted: removing ends the range and fills the `removed_*`
    columns, so the table is the history.
    """

    __tablename__ = "org_group_members"
    __table_args__ = (
        CheckConstraint("NOT lower_inf(valid)", name="valid_has_start"),
        # A group's members, paged by id.
        Index("ix_org_group_members_group_id_id", "group_id", "id"),
        # A user's groups: the resolution of their roles.
        Index("ix_org_group_members_org_id_user_id", "org_id", "user_id"),
    )

    org_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE")
    )
    group_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("org_groups.id", ondelete="CASCADE")
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), index=True
    )
    valid: Mapped[Range[datetime]] = mapped_column(TSTZRANGE)
    added_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    removed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    removed_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    remove_reason: Mapped[str | None] = mapped_column(String(REASON_MAX_LENGTH))


class InvitationEndReason(StrEnum):
    """Why an invitation can no longer be accepted (besides expiry)."""

    ACCEPTED = "accepted"
    DECLINED = "declined"
    REVOKED = "revoked"
    SUPERSEDED = "superseded"


class Invitation(UUIDPrimaryKey, CreatedAt, Base):
    """An invitation of one address into an organization with one role.

    Only the SHA-256 hash of the mailed token is stored; the worker gives the
    token a fresh value for every mail. Old rows are deleted by the cleanup,
    because the address may belong to someone who never signs up. See
    documentation/organizations.md#invitations.
    """

    __tablename__ = "invitations"
    __table_args__ = (
        Index(
            OPEN_INVITATION_INDEX,
            "org_id",
            "email",
            unique=True,
            postgresql_where="ended_at IS NULL",
        ),
        CheckConstraint(
            "(ended_at IS NULL) = (end_reason IS NULL)", name="ended_with_reason"
        ),
        # The organization's invitations, paged by id.
        Index("ix_invitations_org_id_id", "org_id", "id"),
    )

    org_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE")
    )
    # Lower case, as `users.email` is stored.
    email: Mapped[str] = mapped_column(String(255), index=True)
    role_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("org_roles.id", ondelete="CASCADE"), index=True
    )
    invited_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), index=True
    )
    token_hash: Mapped[str] = mapped_column(String(64), index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ended_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    end_reason: Mapped[InvitationEndReason | None] = mapped_column(
        value_enum(InvitationEndReason, length=16)
    )
    accepted_user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), index=True
    )
