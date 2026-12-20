"""Error codes of the permissions module."""

from app.core import Conflict, Forbidden, NotFound


class OwnPlatformRoleError(Forbidden):
    """Nobody grants or revokes their own platform roles."""

    code = "own_platform_role"
    detail = "You cannot change your own platform roles"


class SuperadminCliOnlyError(Forbidden):
    """`superadmin` is granted and revoked only with the command line."""

    code = "superadmin_cli_only"
    detail = "The superadmin role is changed only with the command line"


class PlatformRoleNotEligibleError(Conflict):
    """A platform role needs an active, verified account with a second factor."""

    code = "platform_role_not_eligible"
    detail = "The user needs an active, verified account with a second factor"


class UserNotFoundError(NotFound):
    """No user has this id."""

    code = "user_not_found"
    detail = "User not found"


class AssignmentNotFoundError(NotFound):
    """No open assignment has this id: unknown, revoked or ended."""

    code = "platform_role_assignment_not_found"
    detail = "Platform role assignment not found, revoked or ended"
