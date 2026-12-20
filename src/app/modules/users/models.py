"""ORM models of the users module: the account and what belongs to it.

The `User` entity, its password credential, sessions, email tokens, MFA
methods and recovery codes. The sign-in flows that use them are in the auth
module; this module depends on no other.
"""

import uuid
from datetime import datetime
from enum import Enum as PyEnum
from enum import StrEnum

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    false,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core import (
    Base,
    CreatedAt,
    Timestamps,
    UUIDPrimaryKey,
    utcnow,
    value_enum,
)

# Names of the unique constraints, for telling conflicts apart
# (`constraint_name`).
USERNAME_UNIQUE_INDEX = "uq_users_lower_username"
EMAIL_UNIQUE_CONSTRAINT = "uq_users_email"


def lock_is_active(
    is_locked: bool,  # noqa: FBT001 - the column pair, passed positionally
    locked_until: datetime | None,
    now: datetime | None = None,
) -> bool:
    """Lock rule shared by `User.is_lock_active` and fresh column reads.

    See `documentation/authentication.md#two-kinds-of-lock`.
    """
    if not is_locked:
        return False
    if locked_until is None:
        return True
    return locked_until > (now or utcnow())


class User(UUIDPrimaryKey, Timestamps, Base):
    """A user account."""

    __tablename__ = "users"

    username: Mapped[str] = mapped_column(String(64), nullable=False)
    email: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    display_name: Mapped[str | None] = mapped_column(String(128), nullable=True)

    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    is_email_verified: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False
    )
    is_locked: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    failed_login_attempts: Mapped[int] = mapped_column(
        Integer, default=0, nullable=False
    )
    locked_until: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # Credential version, set by every password change or reset, never by a
    # rehash; NULL: never changed.
    password_changed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # A forced password change is pending. On `users`, not on the credential,
    # so `CurrentUser` checks it without a query.
    password_change_required: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false(), nullable=False
    )

    last_login_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # When the last account-locked mail went out; throttles the next one.
    lock_notice_sent_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    __table_args__ = (
        # Usernames are unique regardless of case and keep the casing the
        # user chose. The login lookup filters on the same expression.
        Index(USERNAME_UNIQUE_INDEX, func.lower(username), unique=True),
    )

    def __str__(self) -> str:
        """Label of the user in the admin panel."""
        return f"{self.username} ({self.email})"

    def is_lock_active(self, now: datetime | None = None) -> bool:
        """Return True while the account is locked (admin or timed lock)."""
        return lock_is_active(self.is_locked, self.locked_until, now)

    def password_changed_after(self, issued_at: int) -> bool:
        """Return True if the password changed after a token's `iat`.

        Compared in whole seconds; see `documentation/authentication.md#tokens`.
        """
        if self.password_changed_at is None:
            return False
        return issued_at < int(self.password_changed_at.timestamp())

    def is_admin_locked(self) -> bool:
        """Return True for the indefinite (admin) lock: `locked_until IS NULL`.

        Only this lock ends sessions; see
        `documentation/authentication.md#two-kinds-of-lock`.
        """
        return self.is_locked and self.locked_until is None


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


class MfaMethodType(PyEnum):
    """A kind of MFA method a user can set up; the column stores the values.

    Only TOTP exists. A new method (SMS, email) adds a value here and a
    migration that replaces the CHECK constraint; see
    `documentation/authentication.md#mfa`.
    """

    TOTP = "totp"


class LoginMethod(PyEnum):
    """What a password login named the account by; audited, never the name itself.

    Stored by the auth module on a login challenge, so the MFA step's audit
    event names it too.
    """

    USERNAME = "username"
    EMAIL = "email"


class MfaMethod(UUIDPrimaryKey, Timestamps, Base):
    """An MFA method a user set up; pending until `confirmed_at` is set."""

    __tablename__ = "mfa_methods"

    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    method: Mapped[MfaMethodType] = mapped_column(
        value_enum(MfaMethodType), nullable=False
    )
    # TOTP: the shared secret, AES-256-GCM encrypted (`v1:<base64>`).
    secret_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Where a delivered code goes (phone number, email address); for methods
    # that send codes, none of which exists yet.
    target: Mapped[str | None] = mapped_column(String(255), nullable=True)
    label: Mapped[str | None] = mapped_column(String(64), nullable=True)
    confirmed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # TOTP: the time step of the last accepted code; a code of this step or
    # an earlier one is refused (RFC 6238 section 5.2).
    last_used_step: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    last_used_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    def __str__(self) -> str:
        """Label in the admin panel, without the secret."""
        state = "confirmed" if self.confirmed_at else "pending"
        return f"{self.method.value} ({state}, user_id={self.user_id})"

    user: Mapped[User] = relationship()

    __table_args__ = (
        UniqueConstraint("user_id", "method", name="uq_mfa_methods_user_id_method"),
        Index("ix_mfa_methods_created_at", "created_at"),
    )


class MfaRecoveryCode(UUIDPrimaryKey, CreatedAt, Base):
    """A single-use MFA recovery code; only its SHA-256 hash is stored."""

    __tablename__ = "mfa_recovery_codes"

    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    code_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    __table_args__ = (
        Index("ix_mfa_recovery_codes_user_id_code_hash", "user_id", "code_hash"),
    )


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


class SessionAudience(StrEnum):
    """Which API a session's tokens are for; the column stores the values.

    A refresh token, a login challenge and an access token of one audience
    are never accepted by the flows of the other.
    """

    USER = "user"
    ADMIN = "admin"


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

    # Claim `amr` (RFC 8176) of the login, copied on every rotation.
    amr: Mapped[list[str]] = mapped_column(
        ARRAY(String(16)), nullable=False, server_default=text("'{pwd}'")
    )
    audience: Mapped[SessionAudience] = mapped_column(
        value_enum(SessionAudience, length=16),
        nullable=False,
        server_default=SessionAudience.USER.value,
    )
    # Last proof of authentication of the family: the login, or the latest
    # step-up with a second factor. The application sets it on every insert
    # and copies it on rotation; the server default only covers writers that
    # do not know the column (code of the previous release during a rolling
    # update), and would silently renew the proof if a rotation forgot it.
    auth_time: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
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
        # The session list pages along `family_id` over the live rows only;
        # rotated rows pile up per user and stay out of the index.
        Index(
            "ix_sessions_user_id_family_id_active",
            "user_id",
            "family_id",
            postgresql_where="is_revoked = false",
        ),
        CheckConstraint(
            "expires_at <= family_expires_at", name="expires_within_family"
        ),
    )
