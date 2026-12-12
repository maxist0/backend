"""Error codes of the auth module."""

from app.core import BadRequest, Conflict, Unauthorized


class UserExistsError(Conflict):
    """The username or the email address is already registered."""

    code = "user_exists"
    detail = "The username or email address is already registered."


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


class EmailAlreadyVerifiedError(BadRequest):
    """A verification email was requested for a verified address."""

    code = "email_already_verified"
    detail = "Email is already verified"


class LoginChallengeInvalidError(Unauthorized):
    """The login challenge is unknown, used, expired or out of attempts.

    Also when the account was locked, deactivated or its password changed
    since the password step; the client signs in again.
    """

    code = "login_challenge_invalid"
    detail = "The sign-in has expired; sign in again"


class InvalidMfaCodeError(Unauthorized):
    """The code given at the MFA step of the login is wrong or used."""

    code = "invalid_mfa_code"
    detail = "Invalid verification code"
