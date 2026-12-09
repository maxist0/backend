"""Error codes of the auth module."""

from app.core import AppError, BadRequest, Conflict, Unauthorized


class UserExistsError(Conflict):
    """The username or the email address is already registered."""

    code = "user_exists"
    detail = "The username or email address is already registered."


class InvalidCredentialsError(Unauthorized):
    """Login refused: unknown user, wrong password, locked or inactive account."""

    code = "invalid_credentials"
    detail = "Invalid username or password"


class InvalidRefreshTokenError(Unauthorized):
    """The refresh cookie is missing, unknown, expired, revoked or reused."""

    code = "invalid_refresh_token"
    detail = "Invalid or expired refresh token"


class SessionNotFoundError(BadRequest):
    """Logout with a refresh cookie that matches no session."""

    code = "session_not_found"
    detail = "Session not found"


class TokenInvalidError(BadRequest):
    """An email token is unknown, of another purpose, or no longer valid.

    One code for every closure; see
    `documentation/authentication.md#pending-email-tokens`.
    """

    code = "token_invalid"
    detail = "The token is not valid"


class TokenExpiredError(BadRequest):
    """An email token's validity has run out."""

    code = "token_expired"
    detail = "The token has expired"


class TokenUsedError(BadRequest):
    """An email token was redeemed already."""

    code = "token_used"
    detail = "The token has already been used"


class WrongPasswordError(BadRequest):
    """The current password given to confirm a change is wrong."""

    code = "wrong_password"
    detail = "Current password is incorrect"


class PasswordUnchangedError(BadRequest):
    """The new password is the current one; refused on every change and reset."""

    code = "password_unchanged"
    detail = "The new password must differ from the current one"


class EmailTakenError(Conflict):
    """The new email address belongs to another account."""

    code = "email_taken"
    detail = "Email already in use"


class EmailUnchangedError(BadRequest):
    """The new email address is the current one."""

    code = "email_unchanged"
    detail = "The new email address is the current address"


class EmailAlreadyVerifiedError(BadRequest):
    """A verification email was requested for a verified address."""

    code = "email_already_verified"
    detail = "Email is already verified"


class TwoFactorNotImplementedError(AppError):
    """Two-factor authentication is not available yet."""

    status = 501
    code = "not_implemented"
    detail = "Two-factor authentication is not yet implemented"
