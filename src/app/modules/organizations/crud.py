"""Database queries of the organizations module; no business rules, no commits.

Queries on the role and group tables run under row-level security: the
caller has bound the session to the organization (`bind_org`), and every
query filters by `org_id` as well. Queries on `invitations` filter by
organization, token hash or address explicitly.
"""

import uuid
from collections.abc import Collection, Sequence
from datetime import datetime, timedelta
from typing import NamedTuple

from sqlalchemy import (
    ColumnElement,
    Select,
    TextClause,
    Uuid,
    and_,
    cast,
    delete,
    exists,
    func,
    null,
    or_,
    select,
    text,
    union_all,
    update,
)
from sqlalchemy.dialects.postgresql import Range
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import (
    OrgRole,
    PageRows,
    Pagination,
    SortColumn,
    SortedPageParams,
    paginate,
    paginate_sorted,
)
from app.modules.organizations.models import (
    Invitation,
    InvitationEndReason,
    Membership,
    Organization,
    OrganizationRole,
    OrgGroup,
    OrgGroupMember,
    OrgRoleAssignment,
    OrgRoleChange,
    OrgRolePermission,
    PrincipalType,
)
from app.modules.users import User


class RoleGrant(NamedTuple):
    """A role someone holds, with what is ticked for it (custom roles)."""

    role_id: uuid.UUID
    builtin_key: OrgRole | None
    stored: list[str]


class RoleSource(NamedTuple):
    """A role someone holds now, and the group it comes through (or None)."""

    user_id: uuid.UUID
    role_id: uuid.UUID
    group_id: uuid.UUID | None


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


def _active_group_membership() -> ColumnElement[bool]:
    return and_(
        OrgGroupMember.removed_at.is_(None), OrgGroupMember.valid.contains(func.now())
    )


def _open_group_membership() -> ColumnElement[bool]:
    """Neither removed nor ended: active or scheduled."""
    return and_(
        OrgGroupMember.removed_at.is_(None),
        or_(
            func.upper_inf(OrgGroupMember.valid),
            func.upper(OrgGroupMember.valid) > func.now(),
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


# The sortable fields of the admin list (`ADMIN_ORGANIZATION_SORT_FIELDS` in
# schemas); names sort without case, as the search compares.
ADMIN_ORGANIZATION_SORT_COLUMNS: dict[str, SortColumn] = {
    "name": SortColumn(Organization.name, case_insensitive=True),
    "created_at": SortColumn(Organization.created_at),
}
# The escape character of the admin search's LIKE pattern.
_ESCAPE = "!"


async def list_organizations_for_admin(
    db: AsyncSession, page: SortedPageParams, q: str | None
) -> PageRows[Organization]:
    """One page of all organizations in the requested sort, and the count.

    `q` is a case-insensitive substring of the name, LIKE's wildcards taken
    literally; a sequential scan, as the admin's user search.
    """
    statement = select(Organization)
    if q:
        escaped = (
            q.lower()
            .replace(_ESCAPE, _ESCAPE * 2)
            .replace("%", f"{_ESCAPE}%")
            .replace("_", f"{_ESCAPE}_")
        )
        statement = statement.where(
            func.lower(Organization.name).like(f"%{escaped}%", escape=_ESCAPE)
        )
    return await paginate_sorted(
        db,
        statement,
        key=Organization.id,
        page=page,
        columns=ADMIN_ORGANIZATION_SORT_COLUMNS,
        count=True,
    )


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
    db: AsyncSession,
    org_id: uuid.UUID,
    role_id: uuid.UUID,
    *,
    lock: bool = False,
    share: bool = False,
) -> OrganizationRole | None:
    """The organization's role with this id unless deleted, or None.

    `lock` takes the row lock that serialises its holder count and its edits;
    `share` takes a share lock that only holds off an edit or a delete.
    """
    query = select(OrganizationRole).where(
        OrganizationRole.org_id == org_id,
        OrganizationRole.id == role_id,
        OrganizationRole.deleted_at.is_(None),
    )
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    elif share:
        query = query.with_for_update(read=True).execution_options(
            populate_existing=True
        )
    return await db.scalar(query)


async def role_existed(db: AsyncSession, org_id: uuid.UUID, role_id: uuid.UUID) -> bool:
    """Whether the organization has or had (deleted) a role with this id."""
    found = await db.scalar(
        select(OrganizationRole.id).where(
            OrganizationRole.org_id == org_id, OrganizationRole.id == role_id
        )
    )
    return found is not None


async def list_role_changes(
    db: AsyncSession, org_id: uuid.UUID, role_id: uuid.UUID, page: Pagination
) -> tuple[list[OrgRoleChange], str | None]:
    """One page of a role's changes, newest first."""
    statement = select(OrgRoleChange).where(
        OrgRoleChange.org_id == org_id, OrgRoleChange.role_id == role_id
    )
    return await paginate(db, statement, key=OrgRoleChange.id, page=page)


async def get_builtin_role(
    db: AsyncSession, org_id: uuid.UUID, key: OrgRole
) -> OrganizationRole | None:
    """The organization's default role with this key."""
    return await db.scalar(
        select(OrganizationRole).where(
            OrganizationRole.org_id == org_id, OrganizationRole.builtin_key == key
        )
    )


async def count_custom_roles(db: AsyncSession, org_id: uuid.UUID) -> int:
    """The organization's custom roles that are not deleted."""
    return (
        await db.scalar(
            select(func.count())
            .select_from(OrganizationRole)
            .where(
                OrganizationRole.org_id == org_id,
                OrganizationRole.builtin_key.is_(None),
                OrganizationRole.deleted_at.is_(None),
            )
        )
        or 0
    )


def _role_sources(
    org_id: uuid.UUID, user_ids: Collection[uuid.UUID] | None
) -> Select[uuid.UUID, uuid.UUID, uuid.UUID | None]:
    """`(user_id, role_id, group_id)` for every role held now.

    Directly (`group_id` NULL) or through a group the user is an active
    member of, while the group is not deleted and the user's membership of
    the organization is active. `user_ids` None: every user.
    """
    direct = select(
        OrgRoleAssignment.principal_id.label("user_id"),
        OrgRoleAssignment.role_id.label("role_id"),
        cast(null(), Uuid).label("group_id"),
    ).where(
        OrgRoleAssignment.org_id == org_id,
        OrgRoleAssignment.principal_type == PrincipalType.USER,
        _active_assignment(),
    )
    through_group = (
        select(
            OrgGroupMember.user_id.label("user_id"),
            OrgRoleAssignment.role_id.label("role_id"),
            OrgGroupMember.group_id.label("group_id"),
        )
        .join(
            OrgGroupMember,
            and_(
                OrgGroupMember.org_id == OrgRoleAssignment.org_id,
                OrgGroupMember.group_id == OrgRoleAssignment.principal_id,
            ),
        )
        .join(OrgGroup, OrgGroup.id == OrgGroupMember.group_id)
        .join(
            Membership,
            and_(
                Membership.org_id == OrgGroupMember.org_id,
                Membership.user_id == OrgGroupMember.user_id,
            ),
        )
        .where(
            OrgRoleAssignment.org_id == org_id,
            OrgRoleAssignment.principal_type == PrincipalType.GROUP,
            _active_assignment(),
            _active_group_membership(),
            OrgGroup.deleted_at.is_(None),
            _active_membership(),
        )
    )
    if user_ids is not None:
        direct = direct.where(OrgRoleAssignment.principal_id.in_(user_ids))
        through_group = through_group.where(OrgGroupMember.user_id.in_(user_ids))
    sources = union_all(direct, through_group).subquery()
    return select(sources.c.user_id, sources.c.role_id, sources.c.group_id)


async def active_role_grants(
    db: AsyncSession, org_id: uuid.UUID, user_id: uuid.UUID
) -> list[RoleGrant]:
    """The roles the user holds now, directly or through groups (the resolution).

    One statement: the sources, the roles and their ticked permissions.
    """
    held = _role_sources(org_id, [user_id]).subquery()
    stored = func.array_agg(OrgRolePermission.permission).filter(
        OrgRolePermission.permission.is_not(None)
    )
    rows = await db.execute(
        select(OrganizationRole.id, OrganizationRole.builtin_key, stored)
        .outerjoin(OrgRolePermission, OrgRolePermission.role_id == OrganizationRole.id)
        .where(
            OrganizationRole.org_id == org_id,
            OrganizationRole.deleted_at.is_(None),
            OrganizationRole.id.in_(select(held.c.role_id)),
        )
        .group_by(OrganizationRole.id)
    )
    return [RoleGrant(role_id, key, list(names or ())) for role_id, key, names in rows]


async def role_sources_of_user(
    db: AsyncSession, org_id: uuid.UUID, user_id: uuid.UUID
) -> list[RoleSource]:
    """Every role the user holds now and where it comes from (for explain)."""
    rows = await db.execute(_role_sources(org_id, [user_id]))
    return [RoleSource(*row) for row in rows]


async def active_role_ids_of_users(
    db: AsyncSession, org_id: uuid.UUID, user_ids: Collection[uuid.UUID]
) -> dict[uuid.UUID, list[uuid.UUID]]:
    """Each user's role ids in the organization, held directly or through groups."""
    sources = _role_sources(org_id, user_ids).subquery()
    rows = await db.execute(
        select(sources.c.user_id, sources.c.role_id)
        .join(OrganizationRole, OrganizationRole.id == sources.c.role_id)
        .where(OrganizationRole.deleted_at.is_(None))
        .distinct()
        .order_by(sources.c.role_id)
    )
    result: dict[uuid.UUID, list[uuid.UUID]] = {user_id: [] for user_id in user_ids}
    for user_id, role_id in rows:
        result[user_id].append(role_id)
    return result


async def active_group_ids_of_users(
    db: AsyncSession, org_id: uuid.UUID, user_ids: Collection[uuid.UUID]
) -> dict[uuid.UUID, list[uuid.UUID]]:
    """Each user's active groups in the organization (not deleted)."""
    rows = await db.execute(
        select(OrgGroupMember.user_id, OrgGroupMember.group_id)
        .join(OrgGroup, OrgGroup.id == OrgGroupMember.group_id)
        .where(
            OrgGroupMember.org_id == org_id,
            OrgGroupMember.user_id.in_(user_ids),
            _active_group_membership(),
            OrgGroup.deleted_at.is_(None),
        )
        .distinct()
        .order_by(OrgGroupMember.group_id)
    )
    result: dict[uuid.UUID, list[uuid.UUID]] = {user_id: [] for user_id in user_ids}
    for user_id, group_id in rows:
        result[user_id].append(group_id)
    return result


async def list_role_holders(
    db: AsyncSession, org_id: uuid.UUID, role_id: uuid.UUID, page: Pagination
) -> tuple[list[Membership], str | None]:
    """One page of the active memberships of the users who hold the role now."""
    sources = _role_sources(org_id, None).subquery()
    statement = select(Membership).where(
        Membership.org_id == org_id,
        _active_membership(),
        Membership.user_id.in_(
            select(sources.c.user_id).where(sources.c.role_id == role_id)
        ),
    )
    return await paginate(db, statement, key=Membership.id, page=page)


async def has_overlapping_assignment(
    db: AsyncSession,
    org_id: uuid.UUID,
    role_id: uuid.UUID,
    principal_type: PrincipalType,
    principal_id: uuid.UUID,
    valid: Range[datetime],
) -> bool:
    """Whether the principal holds the role, unrevoked, somewhere in `valid`."""
    found = await db.scalar(
        select(OrgRoleAssignment.id)
        .where(
            OrgRoleAssignment.org_id == org_id,
            OrgRoleAssignment.role_id == role_id,
            OrgRoleAssignment.principal_type == principal_type,
            OrgRoleAssignment.principal_id == principal_id,
            OrgRoleAssignment.revoked_at.is_(None),
            OrgRoleAssignment.valid.overlaps(valid),
        )
        .limit(1)
    )
    return found is not None


async def count_overlapping_holders(
    db: AsyncSession, org_id: uuid.UUID, role_id: uuid.UUID, valid: Range[datetime]
) -> int:
    """User assignments of the role, unrevoked, whose range overlaps `valid`."""
    return (
        await db.scalar(
            select(func.count())
            .select_from(OrgRoleAssignment)
            .where(
                OrgRoleAssignment.org_id == org_id,
                OrgRoleAssignment.role_id == role_id,
                OrgRoleAssignment.principal_type == PrincipalType.USER,
                OrgRoleAssignment.revoked_at.is_(None),
                OrgRoleAssignment.valid.overlaps(valid),
            )
        )
        or 0
    )


async def count_open_assignments(
    db: AsyncSession,
    org_id: uuid.UUID,
    role_id: uuid.UUID,
    principal_type: PrincipalType,
) -> int:
    """The role's active and scheduled assignments to principals of one type."""
    return (
        await db.scalar(
            select(func.count())
            .select_from(OrgRoleAssignment)
            .where(
                OrgRoleAssignment.org_id == org_id,
                OrgRoleAssignment.role_id == role_id,
                OrgRoleAssignment.principal_type == principal_type,
                _open_assignment(),
            )
        )
        or 0
    )


async def role_in_use(db: AsyncSession, org_id: uuid.UUID, role_id: uuid.UUID) -> bool:
    """Whether the role has an active or scheduled assignment or an open invitation."""
    assigned = exists().where(
        OrgRoleAssignment.org_id == org_id,
        OrgRoleAssignment.role_id == role_id,
        _open_assignment(),
    )
    invited = exists().where(
        Invitation.org_id == org_id, Invitation.role_id == role_id, _open_invitation()
    )
    return bool(await db.scalar(select(or_(assigned, invited))))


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


async def lock_held_assignment(
    db: AsyncSession,
    org_id: uuid.UUID,
    role_id: uuid.UUID,
    user_id: uuid.UUID,
    at: datetime,
) -> OrgRoleAssignment | None:
    """Lock the user's own, unrevoked assignment of the role that covers `at`."""
    return await db.scalar(
        select(OrgRoleAssignment)
        .where(
            OrgRoleAssignment.org_id == org_id,
            OrgRoleAssignment.role_id == role_id,
            OrgRoleAssignment.principal_type == PrincipalType.USER,
            OrgRoleAssignment.principal_id == user_id,
            OrgRoleAssignment.revoked_at.is_(None),
            OrgRoleAssignment.valid.contains(at),
        )
        .with_for_update()
    )


async def lock_open_assignments_of(
    db: AsyncSession,
    org_id: uuid.UUID,
    principal_type: PrincipalType,
    principal_id: uuid.UUID,
) -> Sequence[OrgRoleAssignment]:
    """Lock the principal's assignments in the organization that are still open."""
    rows = await db.scalars(
        select(OrgRoleAssignment)
        .where(
            OrgRoleAssignment.org_id == org_id,
            OrgRoleAssignment.principal_type == principal_type,
            OrgRoleAssignment.principal_id == principal_id,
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
    group_id: uuid.UUID | None,
    role_id: uuid.UUID | None,
    include_closed: bool,
) -> tuple[list[OrgRoleAssignment], str | None]:
    """One page of the organization's role assignments, newest first."""
    statement = select(OrgRoleAssignment).where(OrgRoleAssignment.org_id == org_id)
    if user_id is not None:
        statement = statement.where(
            OrgRoleAssignment.principal_type == PrincipalType.USER,
            OrgRoleAssignment.principal_id == user_id,
        )
    if group_id is not None:
        statement = statement.where(
            OrgRoleAssignment.principal_type == PrincipalType.GROUP,
            OrgRoleAssignment.principal_id == group_id,
        )
    if role_id is not None:
        statement = statement.where(OrgRoleAssignment.role_id == role_id)
    if not include_closed:
        statement = statement.where(_open_assignment())
    return await paginate(db, statement, key=OrgRoleAssignment.id, page=page)


async def get_group(
    db: AsyncSession, org_id: uuid.UUID, group_id: uuid.UUID, *, lock: bool = False
) -> OrgGroup | None:
    """The organization's group with this id unless deleted, or None."""
    query = select(OrgGroup).where(
        OrgGroup.org_id == org_id,
        OrgGroup.id == group_id,
        OrgGroup.deleted_at.is_(None),
    )
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    return await db.scalar(query)


async def list_groups(
    db: AsyncSession, org_id: uuid.UUID, page: Pagination
) -> tuple[list[OrgGroup], str | None]:
    """One page of the organization's groups that are not deleted, newest first."""
    statement = select(OrgGroup).where(
        OrgGroup.org_id == org_id, OrgGroup.deleted_at.is_(None)
    )
    return await paginate(db, statement, key=OrgGroup.id, page=page)


async def count_groups(db: AsyncSession, org_id: uuid.UUID) -> int:
    """The organization's groups that are not deleted."""
    return (
        await db.scalar(
            select(func.count())
            .select_from(OrgGroup)
            .where(OrgGroup.org_id == org_id, OrgGroup.deleted_at.is_(None))
        )
        or 0
    )


async def open_roles_of_group(
    db: AsyncSession, org_id: uuid.UUID, group_id: uuid.UUID
) -> Sequence[OrganizationRole]:
    """The roles assigned to the group, active or scheduled."""
    rows = await db.scalars(
        select(OrganizationRole)
        .join(OrgRoleAssignment, OrgRoleAssignment.role_id == OrganizationRole.id)
        .where(
            OrgRoleAssignment.org_id == org_id,
            OrgRoleAssignment.principal_type == PrincipalType.GROUP,
            OrgRoleAssignment.principal_id == group_id,
            _open_assignment(),
            OrganizationRole.deleted_at.is_(None),
        )
        .distinct()
    )
    return rows.all()


async def is_open_group_member(
    db: AsyncSession, org_id: uuid.UUID, group_id: uuid.UUID, user_id: uuid.UUID
) -> bool:
    """Whether the user is an active or scheduled member of the group."""
    found = await db.scalar(
        select(OrgGroupMember.id)
        .where(
            OrgGroupMember.org_id == org_id,
            OrgGroupMember.group_id == group_id,
            OrgGroupMember.user_id == user_id,
            _open_group_membership(),
        )
        .limit(1)
    )
    return found is not None


async def has_overlapping_group_membership(
    db: AsyncSession,
    org_id: uuid.UUID,
    group_id: uuid.UUID,
    user_id: uuid.UUID,
    valid: Range[datetime],
) -> bool:
    """Whether the user is in the group, not removed, somewhere in `valid`."""
    found = await db.scalar(
        select(OrgGroupMember.id)
        .where(
            OrgGroupMember.org_id == org_id,
            OrgGroupMember.group_id == group_id,
            OrgGroupMember.user_id == user_id,
            OrgGroupMember.removed_at.is_(None),
            OrgGroupMember.valid.overlaps(valid),
        )
        .limit(1)
    )
    return found is not None


async def lock_open_group_memberships(
    db: AsyncSession,
    org_id: uuid.UUID,
    *,
    group_id: uuid.UUID | None = None,
    user_id: uuid.UUID | None = None,
) -> Sequence[OrgGroupMember]:
    """Lock the open group memberships of a group, of a user, or of both."""
    query = select(OrgGroupMember).where(
        OrgGroupMember.org_id == org_id, _open_group_membership()
    )
    if group_id is not None:
        query = query.where(OrgGroupMember.group_id == group_id)
    if user_id is not None:
        query = query.where(OrgGroupMember.user_id == user_id)
    rows = await db.scalars(query.order_by(OrgGroupMember.id).with_for_update())
    return rows.all()


async def list_group_members(
    db: AsyncSession,
    org_id: uuid.UUID,
    group_id: uuid.UUID,
    page: Pagination,
    *,
    include_closed: bool,
) -> tuple[list[OrgGroupMember], str | None]:
    """One page of the group's member rows, newest first."""
    statement = select(OrgGroupMember).where(
        OrgGroupMember.org_id == org_id, OrgGroupMember.group_id == group_id
    )
    if not include_closed:
        statement = statement.where(_open_group_membership())
    return await paginate(db, statement, key=OrgGroupMember.id, page=page)


async def stored_permission_names(db: AsyncSession) -> list[str]:
    """Every permission name ticked for a custom role in any organization.

    Reads through `org_role_permission_names()`, which runs with its
    owner's rights: row-level security hides the other organizations' rows
    from `app_rw`. Returns names only.
    """
    rows = await db.scalars(text("SELECT org_role_permission_names()"))
    return sorted(rows)


def rename_permission_statements(old: str, new: str) -> tuple[TextClause, TextClause]:
    """The statements that rename a permission in every custom role.

    For an Alembic revision after a module renamed a permission it declares:
    `for statement in rename_permission_statements(old, new): op.execute(statement)`.
    A role that ticks both names keeps one row. Plain SQL, so a revision
    does not depend on the model as it is later. See
    documentation/organizations.md#renaming-a-permission.

    Args:
        old: The name the roles store.
        new: The name the module declares now.

    Returns:
        The statements, to run in this order.
    """
    drop_duplicates = text(
        "DELETE FROM org_role_permissions AS old_row "
        "WHERE old_row.permission = :old AND EXISTS ("
        "SELECT 1 FROM org_role_permissions AS new_row "
        "WHERE new_row.role_id = old_row.role_id AND new_row.permission = :new)"
    ).bindparams(old=old, new=new)
    rename = text(
        "UPDATE org_role_permissions SET permission = :new WHERE permission = :old"
    ).bindparams(old=old, new=new)
    return drop_duplicates, rename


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
