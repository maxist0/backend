"""Error codes of the permission check and the platform role assignments."""

from app.core.errors import BadRequest, Conflict, Forbidden


class PermissionDeniedError(Forbidden):
    """The caller does not hold the permission the route needs."""

    code = "permission_denied"
    detail = "You do not have the permission for this action"


class MfaRequiredError(Forbidden):
    """Platform permissions count only in a session signed in with a second factor."""

    code = "mfa_required"
    detail = "Sign in with a second factor to use this action"


class PlatformRoleOverlapError(Conflict):
    """The user already holds the role for part of the requested time range."""

    code = "platform_role_overlap"
    detail = "The user already holds this role in that time range"


class InvalidValidityRangeError(BadRequest):
    """The end of a time range is not after its start, or lies in the past."""

    code = "invalid_validity_range"
    detail = "The end must be after the start and in the future"
