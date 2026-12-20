"""Request and response schemas of the auth module."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.modules.users.schemas import (
    DisplayName,
    MfaCode,
    MfaCodeMethod,
    NewPassword,
    NormalizedEmail,
    UserResponse,
    is_username,
)


class RegisterRequest(BaseModel):
    """User registration request."""

    model_config = ConfigDict(extra="forbid")

    username: str = Field(..., min_length=3, max_length=64)
    email: NormalizedEmail
    password: NewPassword
    display_name: DisplayName | None = None

    @field_validator("username")
    @classmethod
    def validate_username(cls, v: str) -> str:
        """Allow ASCII letters, digits, hyphens and underscores only."""
        if not is_username(v):
            raise ValueError(
                "Username may only contain letters, digits, hyphens, and underscores"
            )
        return v


class PasswordForgotRequest(BaseModel):
    """Request a password-reset email."""

    model_config = ConfigDict(extra="forbid")

    email: NormalizedEmail


class PasswordResetRequest(BaseModel):
    """Complete a password reset using the token from the email link."""

    model_config = ConfigDict(extra="forbid")

    token: str
    new_password: NewPassword


class EmailVerifyRequest(BaseModel):
    """Submit the token of a verification or email-change link."""

    model_config = ConfigDict(extra="forbid")

    token: str


class TokenResponse(BaseModel):
    """A new access token (RFC 6749 section 5.1)."""

    access_token: str
    token_type: Literal["bearer"] = "bearer"  # noqa: S105 - RFC 6749 token type
    expires_in: int = Field(description="Lifetime of the access token in seconds.")


class LoginResponse(TokenResponse):
    """A new access token and the signed-in user."""

    mfa_required: Literal[False] = False
    user: UserResponse
    password_change_required: bool = Field(
        description=(
            "An administrator forced a password change: until "
            "`PUT /users/me/password` succeeds, routes other than the profile, "
            "the password change, refresh and the logouts answer 403 "
            "`password_change_required`."
        )
    )


class MfaChallengeResponse(BaseModel):
    """The password matched; the sign-in waits for an MFA code."""

    mfa_required: Literal[True] = True
    challenge_token: str = Field(
        description="Send it with a code to `POST /auth/login/mfa`."
    )
    expires_in: int = Field(description="Seconds until the challenge ends.")
    methods: list[MfaCodeMethod] = Field(
        description="The kinds of code the account can use for this sign-in."
    )


# The answer of `POST /auth/login`, told apart by `mfa_required`.
LoginResult = Annotated[
    LoginResponse | MfaChallengeResponse,
    Field(discriminator="mfa_required"),
]


class StepUpRequest(BaseModel):
    """A second factor for the admin session's step-up."""

    model_config = ConfigDict(extra="forbid")

    method: MfaCodeMethod
    code: MfaCode


class MfaLoginRequest(BaseModel):
    """The MFA step of a sign-in: the challenge and one code."""

    model_config = ConfigDict(extra="forbid")

    challenge_token: str = Field(..., max_length=128)
    method: MfaCodeMethod
    code: MfaCode
