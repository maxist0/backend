"""Error codes of the users module."""

from app.core import Forbidden


class PasswordChangeRequiredError(Forbidden):
    """A forced password change is pending; raised by `CurrentUser`."""

    code = "password_change_required"
    detail = "The password must be changed first"
