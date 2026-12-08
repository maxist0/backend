"""Error codes of the users module."""

from app.core import Forbidden


class PasswordChangeRequiredError(Forbidden):
    """The account must change its password before it may do anything else.

    Raised by `CurrentUser` while an administrator's forced password change
    is pending. Routes that use `CurrentUser` list it in their responses.
    """

    code = "password_change_required"
    detail = "The password must be changed first"
