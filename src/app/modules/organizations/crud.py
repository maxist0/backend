"""Database queries of the organizations module; no business rules, no commits.

Queries on `org_roles` and `org_role_assignments` run under row-level
security: the caller has bound the session to the organization
(`bind_org`), and every query filters by `org_id` as well. Queries on
`invitations` filter by organization, token hash or address explicitly.
"""

import uuid
from collections.abc import Collection, Sequence
from datetime import datetime, timedelta

from sqlalchemy import ColumnElement, and_, delete, func, or_, select, update
from sqlalchemy.dialects.postgresql import Range
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import OrgRole, Pagination, paginate
from app.modules.organizations.models import (
    Invitation,
    InvitationEndReason,
    Membership,
    Organization,
    OrganizationRole,
    OrgRoleAssignment,
    PrincipalType,
)
from app.modules.users import User


def _active_membership() -> ColumnElement[bool]:
    return and_(Membership.ended_at.is_(None), Membership.valid.contains(func.now()))


def _active_assignment() -> ColumnElement[bool]:
    return and_(
        OrgRoleAssignment.revoked_at.is_(None),
        OrgRoleAssignment.valid.contains(func.now()),
    )


def _open_assignment() -> ColumnElement[bool]:
    """Neither revoked nor ended: active or scheduled."""
    return and_(
        OrgRoleAssignment.revoked_at.is_(None),
        or_(
            func.upper_inf(OrgRoleAssignment.valid),
            func.upper(OrgRoleAssignment.valid) > func.now(),
        ),
    )


async def add_rows(db: AsyncSession, *rows: object) -> None:
    """Insert `rows` and flush, so their ids and defaults are set."""
    db.add_all(rows)
    await db.flush()


async def lock_organization(db: AsyncSession, org_id: uuid.UUID) -> Organization | None:
    """Lock the organization row; serialises the owner and assignment rules."""
    return await db.scalar(
        select(Organization)
        .where(Organization.id == org_id)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    )


async def get_organization(db: AsyncSession, org_id: uuid.UUID) -> Organization | None:
    """The organization, or None."""
    return await db.get(Organization, org_id)


async def get_organizations(
    db: AsyncSession, org_ids: Collection[uuid.UUID]
) -> dict[uuid.UUID, Organization]:
    """The organizations with these ids, by id."""
    rows = await db.scalars(select(Organization).where(Organization.id.in_(org_ids)))
    return {row.id: row for row in rows}


async def get_active_membership(
    db: AsyncSession, org_id: uuid.UUID, user_id: uuid.UUID, *, lock: bool = False
) -> Membership | None:
    """The user's active membership in the organization, or None."""
    query = select(Membership).where(
        Membership.org_id == org_id, Membership.user_id == user_id, _active_membership()
    )
    if lock:
        query = query.with_for_update()
    return await db.scalar(query)


async def list_my_memberships(
    db: AsyncSession, user_id: uuid.UUID, page: Pagination
) -> tuple[list[Membership], str | None]:
    """One page of the user's active memberships, newest first."""
    statement = select(Membership).where(
        Membership.user_id == user_id, _active_membership()
    )
    return await paginate(db, statement, key=Membership.id, page=page)


async def list_active_memberships(
    db: AsyncSession, org_id: uuid.UUID, page: Pagination
) -> tuple[list[Membership], str | None]:
    """One page of the organization's active memberships, newest first."""
    statement = select(Membership).where(
        Membership.org_id == org_id, _active_membership()
    )
    return await paginate(db, statement, key=Membership.id, page=page)


async def get_users(
    db: AsyncSession, user_ids: Collection[uuid.UUID]
) -> dict[uuid.UUID, User]:
    """The users with these ids, by id."""
    rows = await db.scalars(select(User).where(User.id.in_(user_ids)))
    return {row.id: row for row in rows}


async def get_roles(db: AsyncSession, org_id: uuid.UUID) -> Sequence[OrganizationRole]:
    """The organization's roles that are not deleted, oldest first."""
    rows = await db.scalars(
        select(OrganizationRole)
        .where(OrganizationRole.org_id == org_id, OrganizationRole.deleted_at.is_(None))
        .order_by(OrganizationRole.id)
    )
    return rows.all()


async def get_role(
    db: AsyncSession, org_id: uuid.UUID, role_id: uuid.UUID
) -> OrganizationRole | None:
    """The organization's role with this id unless deleted, or None."""
    return await db.scalar(
        select(OrganizationRole).where(
            OrganizationRole.org_id == org_id,
            OrganizationRole.id == role_id,
            OrganizationRole.deleted_at.is_(None),
        )
    )


async def get_builtin_role(
    db: AsyncSession, org_id: uuid.UUID, key: OrgRole
) -> OrganizationRole | None:
    """The organization's default role with this key."""
    return await db.scalar(
        select(OrganizationRole).where(
            OrganizationRole.org_id == org_id, OrganizationRole.builtin_key == key
        )
    )


async def active_roles_of_user(
    db: AsyncSession, org_id: uuid.UUID, user_id: uuid.UUID
) -> Sequence[OrganizationRole]:
    """The roles the user holds in the organization right now (the resolution)."""
    rows = await db.scalars(
        select(OrganizationRole)
        .join(OrgRoleAssignment, OrgRoleAssignment.role_id == OrganizationRole.id)
        .where(
            OrgRoleAssignment.org_id == org_id,
            OrgRoleAssignment.principal_type == PrincipalType.USER,
            OrgRoleAssignment.principal_id == user_id,
            _active_assignment(),
            OrganizationRole.deleted_at.is_(None),
        )
        .distinct()
    )
    return rows.all()


async def active_role_ids_of_users(
    db: AsyncSession, org_id: uuid.UUID, user_ids: Collection[uuid.UUID]
) -> dict[uuid.UUID, list[uuid.UUID]]:
    """Each user's active role ids in the organization."""
    rows = await db.execute(
        select(OrgRoleAssignment.principal_id, OrgRoleAssignment.role_id)
        .join(OrganizationRole, OrganizationRole.id == OrgRoleAssignment.role_id)
        .where(
            OrgRoleAssignment.org_id == org_id,
            OrgRoleAssignment.principal_type == PrincipalType.USER,
            OrgRoleAssignment.principal_id.in_(user_ids),
            _active_assignment(),
            OrganizationRole.deleted_at.is_(None),
        )
        .distinct()
        .order_by(OrgRoleAssignment.role_id)
    )
    result: dict[uuid.UUID, list[uuid.UUID]] = {user_id: [] for user_id in user_ids}
    for user_id, role_id in rows:
        result[user_id].append(role_id)
    return result


async def has_overlapping_assignment(
    db: AsyncSession,
    org_id: uuid.UUID,
    role_id: uuid.UUID,
    user_id: uuid.UUID,
    valid: Range[datetime],
) -> bool:
    """Whether the user holds the role, unrevoked, somewhere in `valid`."""
    found = await db.scalar(
        select(OrgRoleAssignment.id)
        .where(
            OrgRoleAssignment.org_id == org_id,
            OrgRoleAssignment.role_id == role_id,
            OrgRoleAssignment.principal_type == PrincipalType.USER,
            OrgRoleAssignment.principal_id == user_id,
            OrgRoleAssignment.revoked_at.is_(None),
            OrgRoleAssignment.valid.overlaps(valid),
        )
        .limit(1)
    )
    return found is not None


async def lock_open_assignment(
    db: AsyncSession, org_id: uuid.UUID, assignment_id: uuid.UUID
) -> OrgRoleAssignment | None:
    """Lock an assignment that is neither revoked nor ended, or None."""
    return await db.scalar(
        select(OrgRoleAssignment)
        .where(
            OrgRoleAssignment.org_id == org_id,
            OrgRoleAssignment.id == assignment_id,
            _open_assignment(),
        )
        .with_for_update()
    )


async def lock_open_assignments_of_user(
    db: AsyncSession, org_id: uuid.UUID, user_id: uuid.UUID
) -> Sequence[OrgRoleAssignment]:
    """Lock the user's assignments in the organization that are still open."""
    rows = await db.scalars(
        select(OrgRoleAssignment)
        .where(
            OrgRoleAssignment.org_id == org_id,
            OrgRoleAssignment.principal_type == PrincipalType.USER,
            OrgRoleAssignment.principal_id == user_id,
            _open_assignment(),
        )
        .order_by(OrgRoleAssignment.id)
        .with_for_update()
    )
    return rows.all()


async def count_permanent_owners(
    db: AsyncSession,
    org_id: uuid.UUID,
    owner_role_id: uuid.UUID,
    *,
    except_assignment: uuid.UUID | None = None,
    except_user: uuid.UUID | None = None,
) -> int:
    """Owner assignments to users that are active now and have no end.

    Counted only while the user's membership is active and open-ended too.
    `except_*` leave out what the caller is about to end.
    """
    query = (
        select(func.count())
        .select_from(OrgRoleAssignment)
        .join(
            Membership,
            and_(
                Membership.org_id == OrgRoleAssignment.org_id,
                Membership.user_id == OrgRoleAssignment.principal_id,
            ),
        )
        .where(
            OrgRoleAssignment.org_id == org_id,
            OrgRoleAssignment.role_id == owner_role_id,
            OrgRoleAssignment.principal_type == PrincipalType.USER,
            _active_assignment(),
            func.upper_inf(OrgRoleAssignment.valid),
            _active_membership(),
            func.upper_inf(Membership.valid),
        )
    )
    if except_assignment is not None:
        query = query.where(OrgRoleAssignment.id != except_assignment)
    if except_user is not None:
        query = query.where(OrgRoleAssignment.principal_id != except_user)
    return await db.scalar(query) or 0


async def list_assignments(
    db: AsyncSession,
    org_id: uuid.UUID,
    page: Pagination,
    *,
    user_id: uuid.UUID | None,
    role_id: uuid.UUID | None,
    include_closed: bool,
) -> tuple[list[OrgRoleAssignment], str | None]:
    """One page of the organization's user role assignments, newest first."""
    statement = select(OrgRoleAssignment).where(
        OrgRoleAssignment.org_id == org_id,
        OrgRoleAssignment.principal_type == PrincipalType.USER,
    )
    if user_id is not None:
        statement = statement.where(OrgRoleAssignment.principal_id == user_id)
    if role_id is not None:
        statement = statement.where(OrgRoleAssignment.role_id == role_id)
    if not include_closed:
        statement = statement.where(_open_assignment())
    return await paginate(db, statement, key=OrgRoleAssignment.id, page=page)


def _open_invitation() -> ColumnElement[bool]:
    """Neither ended nor expired."""
    return and_(Invitation.ended_at.is_(None), Invitation.expires_at > func.now())


async def end_open_invitation_to(
    db: AsyncSession,
    org_id: uuid.UUID,
    email: str,
    *,
    reason: InvitationEndReason,
    actor_id: uuid.UUID,
) -> None:
    """End the organization's unended invitation to `email`, if there is one."""
    await db.execute(
        update(Invitation)
        .where(
            Invitation.org_id == org_id,
            Invitation.email == email,
            Invitation.ended_at.is_(None),
        )
        .values(ended_at=func.now(), end_reason=reason, ended_by=actor_id)
        .execution_options(synchronize_session=False)
    )


async def count_open_invitations(db: AsyncSession, org_id: uuid.UUID) -> int:
    """The organization's invitations that can still be accepted."""
    return (
        await db.scalar(
            select(func.count())
            .select_from(Invitation)
            .where(Invitation.org_id == org_id, _open_invitation())
        )
        or 0
    )


async def get_invitation_by_token_hash(
    db: AsyncSession, token_hash: str, *, lock: bool = False
) -> Invitation | None:
    """The invitation whose current token has this hash, or None."""
    query = select(Invitation).where(Invitation.token_hash == token_hash)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    return await db.scalar(query)


async def lock_unended_invitation(
    db: AsyncSession,
    invitation_id: uuid.UUID,
    *,
    org_id: uuid.UUID | None = None,
    email: str | None = None,
) -> Invitation | None:
    """Lock an invitation that has not ended (it may have expired), or None.

    `org_id` or `email` narrow it to one organization or one address.
    """
    query = select(Invitation).where(
        Invitation.id == invitation_id, Invitation.ended_at.is_(None)
    )
    if org_id is not None:
        query = query.where(Invitation.org_id == org_id)
    if email is not None:
        query = query.where(Invitation.email == email)
    return await db.scalar(
        query.with_for_update().execution_options(populate_existing=True)
    )


async def list_invitations(
    db: AsyncSession, org_id: uuid.UUID, page: Pagination, *, include_closed: bool
) -> tuple[list[Invitation], str | None]:
    """One page of the organization's invitations, newest first."""
    statement = select(Invitation).where(Invitation.org_id == org_id)
    if not include_closed:
        statement = statement.where(_open_invitation())
    return await paginate(db, statement, key=Invitation.id, page=page)


async def list_open_invitations_to(
    db: AsyncSession, email: str, page: Pagination
) -> tuple[list[Invitation], str | None]:
    """One page of the open invitations to `email`, newest first."""
    statement = select(Invitation).where(Invitation.email == email, _open_invitation())
    return await paginate(db, statement, key=Invitation.id, page=page)


async def delete_old_invitations(
    db: AsyncSession, retention: timedelta, limit: int
) -> int:
    """Delete up to `limit` invitations that stopped being usable over `retention` ago.

    Skips locked rows; one batch of the cleanup.

    Returns:
        The number of deleted invitations.
    """
    cutoff = func.now() - retention
    usable_until = func.least(
        Invitation.expires_at, func.coalesce(Invitation.ended_at, Invitation.expires_at)
    )
    batch = (
        select(Invitation.id)
        .where(usable_until < cutoff)
        .order_by(Invitation.id)
        .limit(limit)
        .with_for_update(skip_locked=True)
    )
    result = await db.execute(
        delete(Invitation)
        .where(Invitation.id.in_(batch.scalar_subquery()))
        .returning(Invitation.id)
        .execution_options(synchronize_session=False)
    )
    return len(result.all())
