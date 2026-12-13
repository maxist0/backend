"""Error codes of the organizations module."""

from app.core import Conflict, Forbidden, NotFound


class OrganizationNotFoundError(NotFound):
    """Unknown organization, or the caller is no active member of it.

    One answer for both, so the existence of an organization stays hidden.
    """

    code = "organization_not_found"
    detail = "Organization not found"


class MemberNotFoundError(NotFound):
    """The user is no active member of the organization."""

    code = "member_not_found"
    detail = "Member not found"


class RoleNotFoundError(NotFound):
    """No role of this organization has the id."""

    code = "role_not_found"
    detail = "Role not found"


class RoleAssignmentNotFoundError(NotFound):
    """No open role assignment of this organization has the id."""

    code = "role_assignment_not_found"
    detail = "Role assignment not found, revoked or ended"


class NotAMemberError(Conflict):
    """A role goes only to an active member of the organization."""

    code = "not_a_member"
    detail = "The user is not a member of this organization"


class RoleAssignmentOverlapError(Conflict):
    """The user holds the role for part of the requested time range already."""

    code = "role_assignment_overlap"
    detail = "The user already holds this role in that time range"


class LastOwnerError(Conflict):
    """The change would leave the organization without an open-ended owner."""

    code = "last_owner"
    detail = "The organization needs at least one owner without an end date"


class OwnRoleAssignmentError(Forbidden):
    """Nobody changes their own role assignments."""

    code = "own_role_assignment"
    detail = "You cannot change your own roles"


class OwnerOnlyError(Forbidden):
    """Only an owner assigns, revokes or removes an owner."""

    code = "owner_only"
    detail = "Only an owner can do this"


class RoleExceedsOwnPermissionsError(Forbidden):
    """The role holds a permission the caller does not hold."""

    code = "role_exceeds_own_permissions"
    detail = "The role holds permissions you do not have"
