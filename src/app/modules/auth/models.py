"""ORM model of the auth module: the login challenge of the MFA step.

The account's tables (credentials, sessions, email tokens, MFA methods) belong
to the users module. The audit trail is a core table (`app.core.audit`).
"""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Index, Integer, String, Uuid, text
from sqlalchemy.orm import Mapped, mapped_column

from app.core import Base, CreatedAt, UUIDPrimaryKey, value_enum
from app.modules.users.models import LoginMethod, SessionAudience


class LoginChallenge(UUIDPrimaryKey, CreatedAt, Base):
    """A login whose password matched, waiting for its MFA code.

    Only the SHA-256 hash of the challenge token is stored.
    """

    __tablename__ = "login_challenges"

    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    consumed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # `users.password_changed_at` when the password was verified: a password
    # change before the second step ends the challenge.
    password_changed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # How the password step named the account, for the MFA step's audit
    # event; NULL on challenges opened before the column existed.
    login_method: Mapped[LoginMethod | None] = mapped_column(
        value_enum(LoginMethod, length=16), nullable=True
    )
    # The sign-in this challenge belongs to: only the MFA step of the same
    # audience completes it.
    audience: Mapped[SessionAudience] = mapped_column(
        value_enum(SessionAudience, length=16),
        nullable=False,
        server_default=SessionAudience.USER.value,
    )

    __table_args__ = (
        Index("ix_login_challenges_user_id", "user_id"),
        Index("ix_login_challenges_expires_at", "expires_at"),
    )
