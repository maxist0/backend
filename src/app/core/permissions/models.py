"""The core table of platform role assignments.

Rows are never deleted: revoking sets the revoke columns, so the table is
the history. See documentation/permissions.md#platform-roles.
"""

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, Index, String, Uuid
from sqlalchemy.dialects.postgresql import TSTZRANGE, Range
from sqlalchemy.orm import Mapped, mapped_column

from app.core.contract import PlatformRole
from app.core.database import Base, CreatedAt, UUIDPrimaryKey, value_enum

REASON_MAX_LENGTH = 500


class PlatformRoleAssignment(UUIDPrimaryKey, CreatedAt, Base):
    """One platform role of one user for a time range."""

    __tablename__ = "platform_role_assignments"
    __table_args__ = (
        # An open start would make the role active since forever.
        CheckConstraint("NOT lower_inf(valid)", name="valid_has_start"),
        # The user filter of the lists, which page along `id`.
        Index("ix_platform_role_assignments_user_id_id", "user_id", "id"),
    )

    # No foreign key: the core does not depend on the users module's table,
    # like `runtime_flag_overrides`. Accounts are anonymised, never deleted,
    # once they could hold a role (a grant needs a verified account).
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    role: Mapped[PlatformRole] = mapped_column(value_enum(PlatformRole, length=32))
    # `[start, end)`; an open end lasts until revoked. Active while it
    # contains `now()` and `revoked_at` is empty.
    valid: Mapped[Range[datetime]] = mapped_column(TSTZRANGE)
    # Empty when the CLI or a job granted it.
    granted_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    grant_reason: Mapped[str | None] = mapped_column(String(REASON_MAX_LENGTH))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    revoke_reason: Mapped[str | None] = mapped_column(String(REASON_MAX_LENGTH))
