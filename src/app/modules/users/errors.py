"""Error codes of the users module."""

from app.core import BadRequest, Conflict, Forbidden, NotFound, Unauthorized


class PasswordChangeRequiredError(Forbidden):
    """A forced password change is pending; raised by `CurrentUser`."""

    code = "password_change_required"
    detail = "The password must be changed first"


class InvalidCredentialsError(Unauthorized):
    """Login refused: unknown user, wrong password, locked or inactive account."""

    code = "invalid_credentials"
    detail = "Invalid username or password"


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


class WrongMfaCodeError(BadRequest):
    """The MFA code given to confirm a change is wrong or used."""

    code = "wrong_mfa_code"
    detail = "Invalid verification code"


class MfaMethodExistsError(Conflict):
    """An MFA method of this type is set up already."""

    code = "mfa_method_exists"
    detail = "This MFA method is already set up"


class NoPendingMfaMethodError(BadRequest):
    """No setup of this MFA method waits for its confirmation."""

    code = "no_pending_mfa_method"
    detail = "There is no MFA method waiting for confirmation"


class MfaNotEnabledError(BadRequest):
    """The action needs a confirmed MFA method, and the user has none."""

    code = "mfa_not_enabled"
    detail = "No MFA method is set up"


class MfaMethodNotFoundError(NotFound):
    """The user has no confirmed MFA method of this type."""

    code = "mfa_method_not_found"
    detail = "This MFA method is not set up"


class PlatformRoleRequiresMfaError(Conflict):
    """The last second factor of an account that holds a platform role."""

    code = "platform_role_requires_mfa"
    detail = "A platform role requires a second factor; it cannot be removed"


class SessionNotFoundError(NotFound):
    """The signed-in user has no live session with this id.

    The same answer for a session of another user, an unknown id and a
    session that ended, so it reveals nothing about other ids.
    """

    code = "session_not_found"
    detail = "Session not found"


class StepUpRequiredError(Forbidden):
    """A `sensitive` permission needs a second factor shown in the last minutes.

    Raised by `require_platform_permission`; the admin confirms with
    `POST /admin/auth/step-up` and repeats the request with the new token.
    """

    code = "step_up_required"
    detail = "Confirm this action with a second factor"


class UserNotFoundError(NotFound):
    """The admin API names a user that does not exist."""

    code = "user_not_found"
    detail = "User not found"


class OwnAccountError(Forbidden):
    """An admin action on the admin's own account; it is made in the public API."""

    code = "own_account"
    detail = "This action is not allowed on your own account"


class PlatformAccountProtectedError(Forbidden):
    """An admin action on an account that holds a platform role.

    A `superadmin` account is changed only through the CLI; an account with
    another platform role (now or scheduled) only by a superadmin.
    """

    code = "platform_account_protected"
    detail = "This account holds a platform role and is protected"


class AccountUnavailableError(Conflict):
    """The account is deactivated or admin-locked, so no reset mail is sent.

    A timed lock (failed sign-ins) does not refuse: a reset is the way out.
    """

    code = "account_unavailable"
    detail = "The account is deactivated or locked by an administrator"
