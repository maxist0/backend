"""Tables of the organizations module.

`organizations` and `memberships` are the index for lookups across
organizations and carry no row-level security; every query on them filters
by the user. `invitations` is such an index too: it is read by token and by
address across organizations. `org_roles` and `org_role_assignments` belong
to one organization's inside and are isolated by row-level security on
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
)
from sqlalchemy.dialects.postgresql import TSTZRANGE, Range
from sqlalchemy.orm import Mapped, mapped_column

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
# The partial unique index that allows one open invitation per address and
# organization; a violation means a concurrent invitation to the address.
OPEN_INVITATION_INDEX = "uq_invitations_org_id_email_open"


class PrincipalType(StrEnum):
    """Who a role assignment is for; groups follow with M1.2 slice 4."""

    USER = "user"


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


class OrganizationRole(UUIDPrimaryKey, CreatedAt, Base):
    """A role of one organization: one of the four default roles, or a custom one.

    Default rows are created with the organization and never change; what
    they hold comes from the module declarations (ADR 0022).
    """

    __tablename__ = "org_roles"
    __table_args__ = (
        # One row per default role and organization; custom rows have no key.
        Index(
            "uq_org_roles_org_id_builtin_key",
            "org_id",
            "builtin_key",
            unique=True,
            postgresql_where="builtin_key IS NOT NULL",
        ),
        CheckConstraint(
            "max_holders IS NULL OR max_holders > 0", name="max_holders_positive"
        ),
    )

    org_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE"), index=True
    )
    builtin_key: Mapped[OrgRole | None] = mapped_column(value_enum(OrgRole, length=16))
    name: Mapped[str] = mapped_column(String(NAME_MAX_LENGTH))
    description: Mapped[str | None] = mapped_column(String(DESCRIPTION_MAX_LENGTH))
    # Empty: unlimited. Custom roles only (M1.2 slice 3).
    max_holders: Mapped[int | None] = mapped_column(Integer)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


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
    # A user id for `user`; no foreign key, because the type decides the table.
    principal_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    valid: Mapped[Range[datetime]] = mapped_column(TSTZRANGE)
    granted_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    grant_reason: Mapped[str | None] = mapped_column(String(REASON_MAX_LENGTH))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    revoke_reason: Mapped[str | None] = mapped_column(String(REASON_MAX_LENGTH))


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
