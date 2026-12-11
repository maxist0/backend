"""ORM models of the auth module: credentials, sessions, email tokens.

Relationships point to `User` only, so the users module does not depend on auth.
The audit trail is a core table (`app.core.audit`).
"""

import uuid
from datetime import datetime
from enum import Enum as PyEnum

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core import Base, CreatedAt, Timestamps, UUIDPrimaryKey, value_enum
from app.modules.users import User


class PasswordCredential(UUIDPrimaryKey, Timestamps, Base):
    """The Argon2 password hash of a user (one per user)."""

    __tablename__ = "password_credentials"

    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid,
        ForeignKey("users.id", ondelete="CASCADE"),
        unique=True,
        nullable=False,
    )
    password_hash: Mapped[str] = mapped_column(String(512), nullable=False)

    def __str__(self) -> str:
        """Label in the admin panel, without the hash."""
        return f"PasswordCredential(user_id={self.user_id})"

    user: Mapped[User] = relationship()


class EmailTokenPurpose(PyEnum):
    """What an email token proves; the column stores the values."""

    VERIFY_EMAIL = "verify_email"
    CHANGE_EMAIL = "change_email"
    RESET_PASSWORD = "reset_password"  # noqa: S105 - token purpose, not a secret


class EmailToken(UUIDPrimaryKey, CreatedAt, Base):
    """A single-use token mailed to the user; only its SHA-256 hash is stored."""

    __tablename__ = "email_tokens"

    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    purpose: Mapped[EmailTokenPurpose] = mapped_column(
        value_enum(EmailTokenPurpose), nullable=False
    )
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    new_email: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # The address an email change replaced, for the notice to it.
    previous_email: Mapped[str | None] = mapped_column(String(255), nullable=True)

    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    used_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    invalidated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    def __str__(self) -> str:
        """Label in the admin panel, without the hash."""
        return f"{self.purpose.value} (user_id={self.user_id})"

    user: Mapped[User] = relationship()

    __table_args__ = (
        Index("ix_email_tokens_token_hash", "token_hash"),
        Index("ix_email_tokens_expires_at", "expires_at"),
        Index("ix_email_tokens_user_purpose", "user_id", "purpose"),
    )


class Session(UUIDPrimaryKey, CreatedAt, Base):
    """A refresh-token session; rotated tokens stay for reuse detection."""

    __tablename__ = "sessions"

    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    family_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    is_revoked: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    revoke_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # The session that replaced this one. No foreign key: only followed by
    # primary key, and a foreign key would only add work to the cleanup.
    replaced_by_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)

    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    # Absolute end of the login's rotation family, copied on every rotation;
    # no session of the family expires later (CHECK below).
    family_expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )

    device_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    device_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    ip_address: Mapped[str | None] = mapped_column(String(45), nullable=True)
    user_agent: Mapped[str | None] = mapped_column(String(512), nullable=True)

    revoked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    def __str__(self) -> str:
        """Label in the admin panel, without the hash."""
        status = "revoked" if self.is_revoked else "active"
        device = self.device_name or "unknown"
        return f"Session({status}, device={device}, ip={self.ip_address})"

    user: Mapped[User] = relationship()

    __table_args__ = (
        Index("ix_sessions_user_id", "user_id"),
        Index("ix_sessions_family_id", "family_id"),
        # The cleanup task deletes in batches ordered by this column.
        Index("ix_sessions_family_expires_at", "family_expires_at"),
        CheckConstraint(
            "expires_at <= family_expires_at", name="expires_within_family"
        ),
    )
