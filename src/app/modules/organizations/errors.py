"""Error codes of the organizations module."""

from app.core import BadRequest, Conflict, Forbidden, NotFound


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


class MemberExceedsOwnPermissionsError(Forbidden):
    """The member to remove holds a permission the caller does not hold."""

    code = "member_exceeds_own_permissions"
    detail = "The member holds permissions you do not have"


class InvitationInvalidError(BadRequest):
    """Unknown token, or the invitation was revoked or replaced by a newer one."""

    code = "invitation_invalid"
    detail = "The invitation is not valid"


class InvitationExpiredError(BadRequest):
    """The invitation's time ran out."""

    code = "invitation_expired"
    detail = "The invitation has expired"


class InvitationUsedError(BadRequest):
    """The invitation was accepted or declined already."""

    code = "invitation_used"
    detail = "The invitation has been used"


class OwnerNotInvitableError(BadRequest):
    """Nobody is invited as owner; an owner assigns the role after joining."""

    code = "owner_not_invitable"
    detail = "The owner role cannot be given by invitation"


class InvitationNotFoundError(NotFound):
    """No open invitation with the id is addressed to the caller or the organization."""

    code = "invitation_not_found"
    detail = "Invitation not found"


class EmailNotVerifiedError(Forbidden):
    """Invitations by id need a verified address: it is what binds them."""

    code = "email_not_verified"
    detail = "Verify your email address first"


class InvitationEmailMismatchError(Conflict):
    """The invitation is addressed to another email address than the account's."""

    code = "invitation_email_mismatch"
    detail = "The invitation is for another email address"


class AlreadyMemberError(Conflict):
    """The caller is an active member of the organization already."""

    code = "already_member"
    detail = "You are already a member of this organization"


class InvitationLimitReachedError(Conflict):
    """The organization has as many open invitations as allowed."""

    code = "invitation_limit_reached"
    detail = "The organization has too many open invitations"


class InvitationConflictError(Conflict):
    """Another invitation to the address was created at the same moment."""

    code = "invitation_conflict"
    detail = "Another invitation to this address was just created"
