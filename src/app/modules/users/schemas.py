"""Request and response schemas of the users module."""

import re
import unicodedata
import uuid
from datetime import datetime
from enum import StrEnum
from typing import Annotated, Any, NamedTuple

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    EmailStr,
    Field,
    TypeAdapter,
    ValidationError,
)

from app.modules.users.models import LoginMethod, MfaMethodType

# Matched with `fullmatch`: `$` in `match` would accept a trailing newline.
_USERNAME_RE = re.compile(r"[a-zA-Z0-9_-]+")


def is_username(value: str) -> bool:
    """Tell whether `value` is a well-formed username (ASCII only).

    A login name is looked up only when this holds: `lower()` in the
    database folds some non-ASCII letters onto ASCII ones.
    """
    return _USERNAME_RE.fullmatch(value) is not None


def _reject_whitespace_and_control_chars(value: object) -> object:
    """Reject instead of silently stripping, e.g. a trailing newline.

    `EmailStr` strips surrounding whitespace and accepts the
    `"Name <addr>"` form; an address field must contain only the address.
    """
    if isinstance(value, str) and any(
        ch.isspace() or not ch.isprintable() for ch in value
    ):
        raise ValueError("Email must not contain whitespace or control characters")
    return value


# RFC 5321-valid address (email-validator via pydantic[email]), stored lower case.
NormalizedEmail = Annotated[
    EmailStr,
    BeforeValidator(_reject_whitespace_and_control_chars),
    AfterValidator(str.lower),
    Field(max_length=255),
]
CurrentPassword = Annotated[str, Field(max_length=128)]
NewPassword = Annotated[str, Field(min_length=8, max_length=128)]

_LOGIN_EMAIL: TypeAdapter[str] = TypeAdapter(NormalizedEmail)


class LoginName(NamedTuple):
    """A submitted login name, classified and ready for the lookup.

    Attributes:
        method: A username or an email address.
        value: The username as submitted (looked up regardless of case), or
            the address normalized as at registration.
    """

    method: LoginMethod
    value: str


def parse_login_name(value: str) -> LoginName | None:
    """Classify a login name, or None if it cannot name any account.

    A username never contains `@`, so the two kinds never overlap and one
    lookup suffices. An address is normalized like `NormalizedEmail` at
    registration (lower case, Unicode normalization), so its spelling does
    not matter; an invalid one names no account. See
    `documentation/authentication.md#login-steps`.

    Args:
        value: The `username` field of the login form.

    Returns:
        The method and the value to look up, or None.
    """
    if is_username(value):
        return LoginName(LoginMethod.USERNAME, value)
    if "@" not in value:
        return None
    try:
        return LoginName(LoginMethod.EMAIL, _LOGIN_EMAIL.validate_python(value))
    except ValidationError:
        return None


def _reject_control_chars(value: str) -> str:
    """Reject control characters and lone surrogates in stored free text.

    PostgreSQL cannot store NUL and a lone surrogate is no UTF-8, so either
    would reach the database as a 500; no control character belongs in a
    name. Format characters such as the zero-width joiner of emoji sequences
    stay allowed.
    """
    if any(unicodedata.category(ch) in {"Cc", "Cs"} for ch in value):
        raise ValueError("Must not contain control characters")
    return value


# A name shown to people: a display name, the label of an MFA method.
DisplayName = Annotated[
    str, AfterValidator(_reject_control_chars), Field(max_length=128)
]
MethodLabel = Annotated[
    str, AfterValidator(_reject_control_chars), Field(min_length=1, max_length=64)
]


class UpdateProfileRequest(BaseModel):
    """Profile fields of the current user; omitted or null fields stay unchanged.

    The email address is changed through `PUT /users/me/email`.
    """

    model_config = ConfigDict(extra="forbid")

    display_name: DisplayName | None = None


class UserResponse(BaseModel):
    """Public user representation returned by the API."""

    id: str
    username: str
    email: str
    display_name: str | None = None
    profile_picture_url: str | None = None
    is_active: bool
    is_email_verified: bool
    # True after an administrator forced a password change: until the
    # password is changed, other routes answer 403 `password_change_required`.
    password_change_required: bool
    created_at: datetime
    last_login_at: datetime | None = None
    # Placeholder until user preferences exist. Any keeps the published schema
    # an open object (`additionalProperties: true`).
    preferences: dict[str, Any] | None = None


class ChangePasswordRequest(BaseModel):
    """Authenticated password change (requires current password)."""

    model_config = ConfigDict(extra="forbid")

    current_password: CurrentPassword
    new_password: NewPassword


class ChangeEmailRequest(BaseModel):
    """Authenticated email change (requires current password)."""

    model_config = ConfigDict(extra="forbid")

    current_password: CurrentPassword
    new_email: NormalizedEmail


class MfaCodeMethod(StrEnum):
    """What proves an MFA step: a code of a set-up method or a recovery code."""

    TOTP = "totp"
    RECOVERY_CODE = "recovery_code"


# A current TOTP code or a recovery code (`xxxx-xxxx-xxxx-xxxx`, any case,
# with or without the hyphens).
MfaCode = Annotated[str, Field(min_length=6, max_length=32)]


class StartTotpRequest(BaseModel):
    """Start setting up an authenticator app (requires the current password)."""

    model_config = ConfigDict(extra="forbid")

    current_password: CurrentPassword
    label: MethodLabel | None = None


class TotpEnrollmentResponse(BaseModel):
    """The secret to add to an authenticator app, as text and as a QR-code URI."""

    method_id: uuid.UUID
    secret: str = Field(description="Base32 secret for manual entry.")
    otpauth_uri: str = Field(
        description="`otpauth://totp/...` URI; render it as a QR code."
    )


class ConfirmTotpRequest(BaseModel):
    """Finish setting up the authenticator app with one of its codes."""

    model_config = ConfigDict(extra="forbid")

    code: str = Field(..., pattern=r"^[0-9]{6}$")


class MfaProofRequest(BaseModel):
    """The current password and an MFA code, to change the MFA setup."""

    model_config = ConfigDict(extra="forbid")

    current_password: CurrentPassword
    method: MfaCodeMethod
    code: MfaCode


class RecoveryCodesResponse(BaseModel):
    """New recovery codes; shown only in this answer."""

    recovery_codes: list[str] = Field(
        description=(
            "Single-use codes for signing in without the MFA method. Every "
            "earlier code stops working. Empty if the account kept its codes."
        )
    )


class SessionResponse(BaseModel):
    """A signed-in session of the user: one login on one device."""

    id: uuid.UUID = Field(
        description=(
            "The session's id; stays the same across token refreshes. Pass it "
            "to `DELETE /users/me/sessions/{session_id}`."
        )
    )
    signed_in_at: datetime = Field(description="When the login happened.")
    last_active_at: datetime = Field(
        description="The last token refresh, or the login if there was none."
    )
    expires_at: datetime = Field(
        description=(
            "When the session ends at the latest; signing in again is needed "
            "after it. A session left unused ends earlier, when its refresh "
            "token expires."
        )
    )
    ip_address: str | None = Field(
        description="Client address of the last login or refresh, if known."
    )
    user_agent: str | None = Field(
        description="`User-Agent` header of the last login or refresh, unparsed."
    )
    device_name: str | None = Field(
        description="`X-Device-Name` header the client sent, if any."
    )
    amr: list[str] = Field(
        description=(
            "How the login was authenticated (RFC 8176): `pwd` for the "
            "password; `mfa` means a second factor too."
        )
    )
    current: bool = Field(
        description="True for the session of the access token of this request."
    )


class MfaMethodResponse(BaseModel):
    """A confirmed MFA method of the signed-in user."""

    id: uuid.UUID
    method: MfaMethodType
    label: str | None
    confirmed_at: datetime
    last_used_at: datetime | None


class MfaOverviewResponse(BaseModel):
    """The signed-in user's MFA methods and what can be added."""

    methods: list[MfaMethodResponse]
    recovery_codes_remaining: int
    enrollable_methods: list[MfaMethodType] = Field(
        description="Methods this server can set up and the user has not set up yet."
    )
