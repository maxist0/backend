"""ORM model of the users module: the `User` entity.

`User` has no relationships to other modules, so this module depends on none.
"""

from datetime import datetime

from sqlalchemy import Boolean, DateTime, Index, Integer, String, false, func
from sqlalchemy.orm import Mapped, mapped_column

from app.core import Base, Timestamps, UUIDPrimaryKey, utcnow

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
    """A user account; credentials and sessions belong to the auth module."""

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
