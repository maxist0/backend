"""Invitations: creating, listing and revoking them, looking up, accepting, declining.

An invitation never creates an account or a session: the invited person
signs in or registers through `auth` and accepts afterwards. See
documentation/organizations.md#invitations.
"""

import secrets
import uuid
from datetime import datetime, timedelta

from sqlalchemy.dialects.postgresql import Range
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import (
    OrgRole,
    Page,
    Pagination,
    Registry,
    bind_org,
    constraint_name,
    database_now,
    get_logger,
    hash_token,
    hit,
    publish,
    runtime_setting,
)
from app.modules.organizations import crud
from app.modules.organizations.errors import (
    AlreadyMemberError,
    EmailNotVerifiedError,
    InvitationConflictError,
    InvitationEmailMismatchError,
    InvitationExpiredError,
    InvitationInvalidError,
    InvitationLimitReachedError,
    InvitationNotFoundError,
    InvitationUsedError,
    OwnerNotInvitableError,
    RoleNotFoundError,
)
from app.modules.organizations.models import (
    OPEN_INVITATION_INDEX,
    Invitation,
    InvitationEndReason,
    Membership,
    OrgRoleAssignment,
    PrincipalType,
)
from app.modules.organizations.schemas import (
    CreateInvitationRequest,
    InvitationDetailsResponse,
    InvitationInviter,
    InvitationOrganization,
    InvitationResponse,
    InvitationRole,
    InvitationStatus,
    MyOrganizationResponse,
)
from app.modules.organizations.service._shared import (
    INVITATION_CREATED,
    INVITATION_DAYS,
    OPEN_INVITATIONS_MAX,
    Access,
    AuditEventType,
    audit,
    check_may_manage,
)
from app.modules.organizations.service.role_assignments import check_holder_limit
from app.modules.users import User
from app.modules.users import service as users_service

logger = get_logger(__name__)

_STATUS_BY_END_REASON = {
    InvitationEndReason.ACCEPTED: InvitationStatus.ACCEPTED,
    InvitationEndReason.DECLINED: InvitationStatus.DECLINED,
    InvitationEndReason.REVOKED: InvitationStatus.REVOKED,
    InvitationEndReason.SUPERSEDED: InvitationStatus.SUPERSEDED,
}


def new_token_hash() -> str:
    """The hash of a fresh token; the worker replaces it with the mailed one."""
    return hash_token(secrets.token_urlsafe(32))


def invitation_status(invitation: Invitation, now: datetime) -> InvitationStatus:
    """Where the invitation stands at `now`."""
    if invitation.end_reason is not None:
        return _STATUS_BY_END_REASON[invitation.end_reason]
    if invitation.expires_at <= now:
        return InvitationStatus.EXPIRED
    return InvitationStatus.PENDING


async def create_invitation(
    db: AsyncSession,
    registry: Registry,
    org_id: uuid.UUID,
    actor: Access,
    actor_id: uuid.UUID,
    body: CreateInvitationRequest,
    ip_address: str | None,
) -> InvitationResponse:
    """Invite an address into the organization with one role and queue the mail.

    An open invitation to the same address ends as `superseded`. The answer
    is the same whether the address has an account or not.

    Args:
        db: The request's session, bound to the organization; committed here.
        registry: The app's registry.
        org_id: The organization.
        actor: What the caller holds in it.
        actor_id: The signed-in member.
        body: The address and the role.
        ip_address: Client IP, for the audit event.

    Returns:
        The new invitation.

    Raises:
        RateLimitedError: The organization sent too many invitations today.
        RoleNotFoundError: No role of the organization has the id.
        OwnerNotInvitableError: The role is `owner`.
        RoleExceedsOwnPermissionsError: The role holds more than the caller.
        InvitationLimitReachedError: Too many open invitations.
        InvitationConflictError: A concurrent invitation to the address won.
    """
    await hit("organizations.invite.org", "100/day", key=str(org_id))
    role = await crud.get_role(db, org_id, body.role_id)
    if role is None:
        raise RoleNotFoundError
    if role.builtin_key is OrgRole.OWNER:
        raise OwnerNotInvitableError
    check_may_manage(registry, actor, role)
    # No organization lock: `invitations` precedes `organizations` in the
    # lock order, and the limit is a bound, not an invariant.
    await crud.end_open_invitation_to(
        db, org_id, body.email, reason=InvitationEndReason.SUPERSEDED, actor_id=actor_id
    )
    if await crud.count_open_invitations(db, org_id) >= runtime_setting(
        OPEN_INVITATIONS_MAX, int
    ):
        raise InvitationLimitReachedError
    # The share lock holds off a concurrent delete of the role until this
    # invitation is committed, so the delete sees it (`role_in_use`); if the
    # delete came first, the role is gone. Taken after the invitation rows,
    # following the lock order.
    if await crud.get_role(db, org_id, role.id, share=True) is None:
        raise RoleNotFoundError
    now = await database_now(db)
    invitation = Invitation(
        org_id=org_id,
        email=body.email,
        role_id=role.id,
        invited_by=actor_id,
        token_hash=new_token_hash(),
        expires_at=now + timedelta(days=runtime_setting(INVITATION_DAYS, int)),
    )
    try:
        await crud.add_rows(db, invitation)
    except IntegrityError as exc:
        if constraint_name(exc) != OPEN_INVITATION_INDEX:
            raise
        raise InvitationConflictError from None
    await audit(
        db,
        AuditEventType.INVITATION_CREATED,
        actor_id=actor_id,
        org_id=org_id,
        details={"invitation_id": str(invitation.id), "role_id": str(role.id)},
        ip_address=ip_address,
    )
    await publish(db, INVITATION_CREATED, invitation_id=str(invitation.id))
    response = _response(invitation, now)
    await db.commit()
    logger.info(
        "organizations.invitation_created",
        org_id=str(org_id),
        invitation_id=str(invitation.id),
    )
    return response


async def list_invitations(
    db: AsyncSession, org_id: uuid.UUID, page: Pagination, *, include_closed: bool
) -> Page[InvitationResponse]:
    """One page of the organization's invitations, newest first.

    Args:
        db: The request's session.
        org_id: The organization.
        page: The route's pagination.
        include_closed: Also accepted, declined, revoked, replaced and expired ones.

    Returns:
        The page.
    """
    rows, next_cursor = await crud.list_invitations(
        db, org_id, page, include_closed=include_closed
    )
    now = await database_now(db)
    return Page(items=[_response(row, now) for row in rows], next_cursor=next_cursor)


async def revoke_invitation(
    db: AsyncSession,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    invitation_id: uuid.UUID,
    ip_address: str | None,
) -> InvitationResponse:
    """End an invitation of the organization that has not ended yet.

    Args:
        db: The request's session; committed here.
        org_id: The organization.
        actor_id: The signed-in member.
        invitation_id: The invitation.
        ip_address: Client IP, for the audit event.

    Returns:
        The revoked invitation.

    Raises:
        InvitationNotFoundError: Unknown or ended already.
    """
    invitation = await crud.lock_unended_invitation(db, invitation_id, org_id=org_id)
    if invitation is None:
        raise InvitationNotFoundError
    now = await database_now(db)
    _end(invitation, InvitationEndReason.REVOKED, actor_id, now)
    await db.flush()
    await audit(
        db,
        AuditEventType.INVITATION_REVOKED,
        actor_id=actor_id,
        org_id=org_id,
        details={"invitation_id": str(invitation.id)},
        ip_address=ip_address,
    )
    response = _response(invitation, now)
    await db.commit()
    return response


async def lookup_invitation(db: AsyncSession, token: str) -> InvitationDetailsResponse:
    """What an invitation link offers: organization, role, inviter, address.

    Args:
        db: The request's session; only reads.
        token: The token from the link.

    Returns:
        The invitation's details.

    Raises:
        RateLimitedError: The token was looked up too often.
        InvitationInvalidError: Unknown token, revoked or replaced.
        InvitationExpiredError: The time ran out.
        InvitationUsedError: Accepted or declined already.
    """
    token_hash = hash_token(token)
    await hit("organizations.invitation_lookup.token", "10/minute", key=token_hash)
    invitation = _check_usable(
        await crud.get_invitation_by_token_hash(db, token_hash),
        await database_now(db),
        path="lookup",
    )
    details = await _details(db, invitation)
    if (
        details is None
    ):  # pragma: no cover - a role with open invitations is not deleted
        raise InvitationInvalidError
    return details


async def list_my_invitations(
    db: AsyncSession, user: User, page: Pagination
) -> Page[InvitationDetailsResponse]:
    """One page of the open invitations to the caller's verified address.

    Args:
        db: The request's session; only reads.
        user: The signed-in user.
        page: The route's pagination.

    Returns:
        The page, newest first.

    Raises:
        EmailNotVerifiedError: The address is not verified.
    """
    if not user.is_email_verified:
        raise EmailNotVerifiedError
    rows, next_cursor = await crud.list_open_invitations_to(db, user.email, page)
    items = [details for row in rows if (details := await _details(db, row))]
    return Page(items=items, next_cursor=next_cursor)


async def accept_invitation_by_token(
    db: AsyncSession, user: User, token: str, ip_address: str | None
) -> MyOrganizationResponse:
    """Join the organization of the invitation link; verifies the address if needed.

    The token proves control of the mailbox, so an unverified account
    whose address is the invited one is verified with the same commit.

    Args:
        db: The request's session; committed here.
        user: The signed-in user.
        token: The token from the link.
        ip_address: Client IP, for the audit events.

    Returns:
        The organization the user joined.

    Raises:
        InvitationInvalidError: Unknown token, revoked or replaced.
        InvitationExpiredError: The time ran out.
        InvitationUsedError: Accepted or declined already.
        InvitationEmailMismatchError: Addressed to another address.
        AlreadyMemberError: The user is a member already.
        RoleLimitReachedError: The role has as many holders as it allows.
    """
    locked = await crud.get_invitation_by_token_hash(db, hash_token(token), lock=True)
    now = await database_now(db)
    invitation = _check_usable(locked, now, path="accept")
    if invitation.email != user.email:
        _refused("email_mismatch", "accept", invitation)
        raise InvitationEmailMismatchError
    # Lock order: invitations, email_tokens, users, then the organization's tables.
    await users_service.verify_email_by_invitation(
        db, user.id, invitation.email, ip_address=ip_address
    )
    return await _join(db, invitation, user.id, now, ip_address)


async def accept_invitation(
    db: AsyncSession, user: User, invitation_id: uuid.UUID, ip_address: str | None
) -> MyOrganizationResponse:
    """Join the organization of an open invitation to the caller's verified address.

    Args:
        db: The request's session; committed here.
        user: The signed-in user.
        invitation_id: The invitation.
        ip_address: Client IP, for the audit event.

    Returns:
        The organization the user joined.

    Raises:
        EmailNotVerifiedError: The address is not verified.
        InvitationNotFoundError: Not addressed to the caller, or ended.
        InvitationExpiredError: The time ran out.
        AlreadyMemberError: The user is a member already.
        RoleLimitReachedError: The role has as many holders as it allows.
    """
    invitation, now = await _lock_mine(db, user, invitation_id)
    return await _join(db, invitation, user.id, now, ip_address)


async def decline_invitation(
    db: AsyncSession, user: User, invitation_id: uuid.UUID, ip_address: str | None
) -> None:
    """Decline an open invitation to the caller's verified address.

    Args:
        db: The request's session; committed here.
        user: The signed-in user.
        invitation_id: The invitation.
        ip_address: Client IP, for the audit event.

    Raises:
        EmailNotVerifiedError: The address is not verified.
        InvitationNotFoundError: Not addressed to the caller, or ended.
        InvitationExpiredError: The time ran out.
    """
    invitation, now = await _lock_mine(db, user, invitation_id)
    _end(invitation, InvitationEndReason.DECLINED, user.id, now)
    await db.flush()
    await audit(
        db,
        AuditEventType.INVITATION_DECLINED,
        actor_id=user.id,
        org_id=invitation.org_id,
        target_user_id=user.id,
        details={"invitation_id": str(invitation.id)},
        ip_address=ip_address,
    )
    await db.commit()


async def _lock_mine(
    db: AsyncSession, user: User, invitation_id: uuid.UUID
) -> tuple[Invitation, datetime]:
    if not user.is_email_verified:
        raise EmailNotVerifiedError
    invitation = await crud.lock_unended_invitation(db, invitation_id, email=user.email)
    if invitation is None:
        raise InvitationNotFoundError
    now = await database_now(db)
    if invitation.expires_at <= now:
        raise InvitationExpiredError
    return invitation, now


async def _join(
    db: AsyncSession,
    invitation: Invitation,
    user_id: uuid.UUID,
    now: datetime,
    ip_address: str | None,
) -> MyOrganizationResponse:
    """Make the user a member with the invitation's role; ends it. Commits."""
    org_id = invitation.org_id
    await bind_org(db, org_id)
    organization = await crud.lock_organization(db, org_id)
    if organization is None:  # pragma: no cover - deleting it deletes its invitations
        raise InvitationInvalidError
    if await crud.get_active_membership(db, org_id, user_id) is not None:
        raise AlreadyMemberError
    # The role is locked after the organization (lock order), so a holder
    # limit is counted like an assignment; a full role keeps the invitation
    # open.
    role = await crud.get_role(db, org_id, invitation.role_id, lock=True)
    if role is None:  # pragma: no cover - a role with open invitations is not deleted
        raise InvitationInvalidError
    await check_holder_limit(db, role, Range(now, None, bounds="[)"))
    membership = Membership(
        org_id=org_id, user_id=user_id, valid=Range(now, None, bounds="[)")
    )
    assignment = OrgRoleAssignment(
        org_id=org_id,
        role_id=role.id,
        principal_type=PrincipalType.USER,
        principal_id=user_id,
        valid=Range(now, None, bounds="[)"),
        granted_by=invitation.invited_by,
    )
    _end(invitation, InvitationEndReason.ACCEPTED, user_id, now)
    invitation.accepted_user_id = user_id
    await crud.add_rows(db, membership, assignment)
    await audit(
        db,
        AuditEventType.INVITATION_ACCEPTED,
        actor_id=user_id,
        org_id=org_id,
        target_user_id=user_id,
        details={
            "invitation_id": str(invitation.id),
            "membership_id": str(membership.id),
            "assignment_id": str(assignment.id),
            "role_id": str(role.id),
        },
        ip_address=ip_address,
    )
    response = MyOrganizationResponse(
        id=org_id, name=organization.name, joined_at=now, member_until=None
    )
    await db.commit()
    logger.info(
        "organizations.invitation_accepted",
        org_id=str(org_id),
        user_id=str(user_id),
        invitation_id=str(invitation.id),
    )
    return response


def _check_usable(
    invitation: Invitation | None, now: datetime, *, path: str
) -> Invitation:
    """Refuse an invitation that cannot be accepted, with the code that says why."""
    if invitation is None:
        _refused("invalid", path, None)
        raise InvitationInvalidError
    if invitation.end_reason in {
        InvitationEndReason.REVOKED,
        InvitationEndReason.SUPERSEDED,
    }:
        _refused("invalid", path, invitation)
        raise InvitationInvalidError
    if invitation.end_reason is not None:
        _refused("used", path, invitation)
        raise InvitationUsedError
    if invitation.expires_at <= now:
        _refused("expired", path, invitation)
        raise InvitationExpiredError
    return invitation


def _refused(reason: str, path: str, invitation: Invitation | None) -> None:
    logger.info(
        "organizations.invitation_refused",
        reason=reason,
        path=path,
        invitation_id=str(invitation.id) if invitation else None,
    )


def _end(
    invitation: Invitation,
    reason: InvitationEndReason,
    actor_id: uuid.UUID,
    now: datetime,
) -> None:
    invitation.ended_at = now
    invitation.end_reason = reason
    invitation.ended_by = actor_id


async def _details(
    db: AsyncSession, invitation: Invitation
) -> InvitationDetailsResponse | None:
    """The invited person's view; None if the role is gone."""
    # `org_roles` is isolated by row-level security.
    await bind_org(db, invitation.org_id)
    role = await crud.get_role(db, invitation.org_id, invitation.role_id)
    organization = await crud.get_organization(db, invitation.org_id)
    if role is None or organization is None:
        return None
    inviter = (
        (await crud.get_users(db, [invitation.invited_by])).get(invitation.invited_by)
        if invitation.invited_by is not None
        else None
    )
    return InvitationDetailsResponse(
        id=invitation.id,
        email=invitation.email,
        organization=InvitationOrganization(id=organization.id, name=organization.name),
        role=InvitationRole(id=role.id, key=role.builtin_key, name=role.name),
        invited_by=InvitationInviter(
            username=inviter.username, display_name=inviter.display_name
        )
        if inviter is not None
        else None,
        expires_at=invitation.expires_at,
    )


def _response(invitation: Invitation, now: datetime) -> InvitationResponse:
    return InvitationResponse(
        id=invitation.id,
        email=invitation.email,
        role_id=invitation.role_id,
        status=invitation_status(invitation, now),
        invited_by=invitation.invited_by,
        created_at=invitation.created_at,
        expires_at=invitation.expires_at,
        ended_at=invitation.ended_at,
        ended_by=invitation.ended_by,
    )
