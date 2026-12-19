"""Row-level security of the role, assignment and group tables of organizations.

Acceptance criterion of Roadmap M1.2: a query without an `org_id` filter, in a
session bound to one organization, returns only that organization's rows.
The policy compares `org_id` with `app.org_id`, which `bind_org` sets for the
transaction and the session re-applies in each later one. `app_rw` is
`NOBYPASSRLS`; the owner (the `db` helper) bypasses the policies, so fixtures
write any row and the assertions read every row.

Memberships and assignments are the history: `app_rw` can neither delete nor
truncate them.
"""

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, func, select, text, update
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import bind_org
from app.modules.organizations.models import OrganizationRole, OrgRoleAssignment
from tests.helpers import (
    ORGS,
    Db,
    app_of,
    bearer,
    call_in_app,
    forge_access_token,
    insert_group,
    insert_group_member,
    insert_membership,
    insert_org_role_assignment,
    insert_organization,
    jwt_secret,
    org_role_id,
)
from tests.integration.modules.organizations.conftest import AccountFactory

ROLES = "SELECT count(*) FROM org_roles"
ASSIGNMENTS = "SELECT count(*) FROM org_role_assignments"
SET_ORG = "SELECT set_config('app.org_id', :org, true)"
INSERT_ROLE = (
    "INSERT INTO org_roles (id, org_id, name) "
    "VALUES (gen_random_uuid(), CAST(:org AS uuid), 'Custom')"
)
INSERT_ASSIGNMENT = (
    "INSERT INTO org_role_assignments "
    "(id, org_id, role_id, principal_type, principal_id, valid) "
    "VALUES (gen_random_uuid(), CAST(:org AS uuid), CAST(:role AS uuid), 'user', "
    "CAST(:user AS uuid), tstzrange(now(), NULL, '[)'))"
)
POOL_CYCLES = 50


@dataclass(frozen=True)
class TwoOrgs:
    """Two organizations, each with four roles and one owner assignment."""

    first: str
    second: str
    alice: str
    bob: str


@pytest.fixture
def two_orgs(db: Db, account: AccountFactory) -> TwoOrgs:
    alice, bob = account("alice"), account("bob")
    first = insert_organization(db, alice.id, "First")
    second = insert_organization(db, bob.id, "Second")
    for org, user in ((first, alice), (second, bob)):
        insert_membership(db, org, user.id)
        insert_org_role_assignment(db, org, org_role_id(db, org, "owner"), user.id)
    return TwoOrgs(first, second, alice.id, bob.id)


def _in_session[T](
    client: TestClient, work: Callable[[AsyncSession], Awaitable[T]]
) -> T:
    """Run `work` in a fresh session of the app's factory (as `app_rw`)."""

    async def _run() -> T:
        async with app_of(client).state.session_factory() as session:
            return await work(session)

    return call_in_app(client, _run)


async def _visible(session: AsyncSession) -> tuple[set[uuid.UUID], set[uuid.UUID]]:
    """The `org_id`s of the roles and of the assignments the session sees."""
    roles = await session.scalars(select(OrganizationRole.org_id))
    assignments = await session.scalars(select(OrgRoleAssignment.org_id))
    return set(roles), set(assignments)


def _bound_run(engine: Engine, bound_to: str, sql: str, **params: object) -> int:
    """Run one statement as `app_rw` in a transaction bound to an organization."""
    with engine.begin() as conn:
        conn.execute(text(SET_ORG), {"org": bound_to})
        return conn.execute(text(sql), params).rowcount


@pytest.mark.usefixtures("two_orgs")
class TestOwnerPremise:
    def test_the_owner_sees_every_row_so_the_other_tests_prove_the_policy(
        self, db: Db
    ) -> None:
        assert db.scalar(ROLES) == 8
        assert db.scalar(ASSIGNMENTS) == 2


@pytest.mark.usefixtures("two_orgs")
class TestWithoutBinding:
    def test_the_application_role_sees_no_role_and_no_assignment(
        self, rw_engine: Engine
    ) -> None:
        with rw_engine.connect() as conn:
            assert conn.execute(text(ROLES)).scalar() == 0
            assert conn.execute(text(ASSIGNMENTS)).scalar() == 0

    def test_an_insert_without_binding_is_refused(
        self, rw_engine: Engine, two_orgs: TwoOrgs
    ) -> None:
        with (
            rw_engine.connect() as conn,
            pytest.raises(ProgrammingError, match="row-level security"),
        ):
            conn.execute(text(INSERT_ROLE), {"org": two_orgs.first})

    def test_an_update_without_binding_changes_nothing(
        self, db: Db, rw_engine: Engine
    ) -> None:
        with rw_engine.begin() as conn:
            result = conn.execute(text("UPDATE org_roles SET name = 'Hijacked'"))

        assert result.rowcount == 0
        assert db.scalar("SELECT count(*) FROM org_roles WHERE name = 'Hijacked'") == 0


class TestBindingInSql:
    """`set_config(..., true)` as `bind_org` runs it."""

    def test_a_query_without_org_filter_returns_only_the_bound_organization(
        self, rw_engine: Engine, two_orgs: TwoOrgs
    ) -> None:
        with rw_engine.begin() as conn:
            conn.execute(text(SET_ORG), {"org": two_orgs.first})

            roles = conn.execute(text("SELECT DISTINCT org_id FROM org_roles")).all()
            assigned = conn.execute(
                text("SELECT DISTINCT org_id FROM org_role_assignments")
            ).all()
            count = conn.execute(text(ROLES)).scalar()

        assert [str(row.org_id) for row in roles] == [two_orgs.first]
        assert [str(row.org_id) for row in assigned] == [two_orgs.first]
        assert count == 4

    def test_the_binding_ends_with_the_transaction(
        self, rw_engine: Engine, two_orgs: TwoOrgs
    ) -> None:
        """Transaction-local, so it cannot leak through a pooled connection."""
        with rw_engine.connect() as conn:
            with conn.begin():
                conn.execute(text(SET_ORG), {"org": two_orgs.first})
                assert conn.execute(text(ROLES)).scalar() == 4
            with conn.begin():
                assert conn.execute(text(ROLES)).scalar() == 0
                assert conn.execute(text(ASSIGNMENTS)).scalar() == 0

    @pytest.mark.usefixtures("two_orgs")
    def test_binding_to_an_unknown_organization_shows_nothing(
        self, rw_engine: Engine
    ) -> None:
        with rw_engine.begin() as conn:
            conn.execute(text(SET_ORG), {"org": str(uuid.uuid4())})

            assert conn.execute(text(ROLES)).scalar() == 0

    @pytest.mark.usefixtures("two_orgs")
    def test_an_empty_binding_shows_nothing_instead_of_failing(
        self, rw_engine: Engine
    ) -> None:
        """After a transaction-local binding `current_setting` yields `''`.

        Cast to `uuid` it would be an error; the policy's `NULLIF` makes it NULL,
        which matches no row.
        """
        with rw_engine.begin() as conn:
            conn.execute(text(SET_ORG), {"org": ""})

            assert conn.execute(text(ROLES)).scalar() == 0
            assert conn.execute(text(ASSIGNMENTS)).scalar() == 0


class TestWithCheck:
    def test_an_insert_for_another_organization_is_refused(
        self, db: Db, rw_engine: Engine, two_orgs: TwoOrgs
    ) -> None:
        with pytest.raises(ProgrammingError, match="row-level security"):
            _bound_run(rw_engine, two_orgs.first, INSERT_ROLE, org=two_orgs.second)

        assert db.scalar(ROLES) == 8

    def test_an_assignment_for_another_organization_is_refused(
        self, db: Db, rw_engine: Engine, two_orgs: TwoOrgs
    ) -> None:
        with pytest.raises(ProgrammingError, match="row-level security"):
            _bound_run(
                rw_engine,
                two_orgs.first,
                INSERT_ASSIGNMENT,
                org=two_orgs.second,
                role=org_role_id(db, two_orgs.second, "guest"),
                user=two_orgs.alice,
            )

        assert db.scalar(ASSIGNMENTS) == 2

    def test_an_insert_for_the_bound_organization_works(
        self, db: Db, rw_engine: Engine, two_orgs: TwoOrgs
    ) -> None:
        _bound_run(rw_engine, two_orgs.first, INSERT_ROLE, org=two_orgs.first)

        assert db.scalar(ROLES) == 9

    def test_a_row_cannot_be_moved_to_another_organization(
        self, db: Db, rw_engine: Engine, two_orgs: TwoOrgs
    ) -> None:
        with pytest.raises(ProgrammingError, match="row-level security"):
            _bound_run(
                rw_engine,
                two_orgs.first,
                "UPDATE org_roles SET org_id = CAST(:o AS uuid)",
                o=two_orgs.second,
            )

        assert (
            db.scalar(
                "SELECT count(*) FROM org_roles WHERE org_id = CAST(:o AS uuid)",
                o=two_orgs.first,
            )
            == 4
        )

    def test_an_update_reaches_only_the_bound_organization(
        self, db: Db, rw_engine: Engine, two_orgs: TwoOrgs
    ) -> None:
        touched = _bound_run(
            rw_engine, two_orgs.first, "UPDATE org_roles SET description = 'touched'"
        )

        assert touched == 4
        rows = db.rows(
            "SELECT DISTINCT org_id FROM org_roles WHERE description = 'touched'"
        )
        assert [str(row["org_id"]) for row in rows] == [two_orgs.first]


class TestBindOrg:
    """`bind_org` on the app's own session class, as a request uses it."""

    def test_a_bound_session_sees_only_its_organization(
        self, client: TestClient, two_orgs: TwoOrgs
    ) -> None:
        async def work(session: AsyncSession) -> tuple[set[uuid.UUID], set[uuid.UUID]]:
            await bind_org(session, uuid.UUID(two_orgs.first))
            return await _visible(session)

        roles, assignments = _in_session(client, work)

        assert roles == {uuid.UUID(two_orgs.first)}
        assert assignments == {uuid.UUID(two_orgs.first)}

    def test_binding_another_organization_switches_the_view(
        self, client: TestClient, two_orgs: TwoOrgs
    ) -> None:
        async def work(session: AsyncSession) -> set[uuid.UUID]:
            await bind_org(session, uuid.UUID(two_orgs.first))
            await bind_org(session, uuid.UUID(two_orgs.second))
            roles, _ = await _visible(session)
            return roles

        assert _in_session(client, work) == {uuid.UUID(two_orgs.second)}

    def test_the_binding_holds_after_a_commit_in_the_same_session(
        self, client: TestClient, two_orgs: TwoOrgs
    ) -> None:
        """A service may commit more than once; each new transaction is bound again."""

        async def work(session: AsyncSession) -> list[int]:
            await bind_org(session, uuid.UUID(two_orgs.first))
            counts = []
            for _ in range(3):
                counts.append(
                    await session.scalar(select(func.count(OrganizationRole.id))) or 0
                )
                await session.commit()
            return counts

        assert _in_session(client, work) == [4, 4, 4]

    def test_the_binding_holds_after_a_rollback_in_the_same_session(
        self, client: TestClient, two_orgs: TwoOrgs
    ) -> None:
        async def work(session: AsyncSession) -> int:
            await bind_org(session, uuid.UUID(two_orgs.first))
            await session.rollback()
            return await session.scalar(select(func.count(OrganizationRole.id))) or 0

        assert _in_session(client, work) == 4

    def test_a_fresh_session_sees_nothing_on_a_connection_a_bound_one_used(
        self, client: TestClient, two_orgs: TwoOrgs
    ) -> None:
        """The pool hands a bound connection out again; nothing of the binding stays."""

        async def bound(session: AsyncSession) -> int:
            await bind_org(session, uuid.UUID(two_orgs.first))
            await session.commit()
            assert await session.scalar(select(func.count(OrganizationRole.id))) == 4
            return await _backend_pid(session)

        async def fresh(session: AsyncSession) -> tuple[int, int, int]:
            roles, assignments = await _visible(session)
            return await _backend_pid(session), len(roles), len(assignments)

        used = _in_session(client, bound)
        seen: list[int] = []
        for _ in range(POOL_CYCLES):
            pid, roles, assignments = _in_session(client, fresh)
            assert (roles, assignments) == (0, 0)
            seen.append(pid)
            if pid == used:
                break

        assert used in seen, "the pool never reused the bound connection"

    def test_a_request_leaves_no_binding_on_its_connection(
        self, client: TestClient, two_orgs: TwoOrgs
    ) -> None:
        token = forge_access_token(two_orgs.alice, secret=jwt_secret())
        r = client.get(
            f"{ORGS}/{two_orgs.first}/members/me/permissions", headers=bearer(token)
        )
        assert r.status_code == 200, r.text

        async def fresh(session: AsyncSession) -> tuple[int, int]:
            roles, assignments = await _visible(session)
            return len(roles), len(assignments)

        assert {_in_session(client, fresh) for _ in range(POOL_CYCLES)} == {(0, 0)}


class TestUpdateThroughTheSession:
    def test_a_bound_session_cannot_change_another_organizations_rows(
        self, client: TestClient, db: Db, two_orgs: TwoOrgs
    ) -> None:
        async def work(session: AsyncSession) -> int:
            await bind_org(session, uuid.UUID(two_orgs.first))
            result = await session.execute(
                update(OrganizationRole)
                .where(OrganizationRole.org_id == uuid.UUID(two_orgs.second))
                .values(name="Hijacked")
            )
            await session.commit()
            return result.rowcount  # ty: ignore[missing-attribute]  # CursorResult of an UPDATE

        assert _in_session(client, work) == 0
        assert db.scalar("SELECT count(*) FROM org_roles WHERE name = 'Hijacked'") == 0


async def _backend_pid(session: AsyncSession) -> int:
    return int(await session.scalar(text("SELECT pg_backend_pid()")) or 0)


class TestHistoryTables:
    """Memberships and assignments are never deleted: the tables are the history."""

    @pytest.mark.parametrize("table", ["memberships", "org_role_assignments"])
    @pytest.mark.parametrize("statement", ["DELETE FROM {}", "TRUNCATE {}"])
    @pytest.mark.usefixtures("two_orgs")
    def test_the_application_role_can_neither_delete_nor_truncate(
        self, db: Db, rw_engine: Engine, table: str, statement: str
    ) -> None:
        before = db.scalar(f"SELECT count(*) FROM {table}")
        assert before == 2

        with (
            rw_engine.connect() as conn,
            pytest.raises(ProgrammingError, match="permission denied"),
        ):
            conn.execute(text(statement.format(table)))

        assert db.scalar(f"SELECT count(*) FROM {table}") == before

    def test_the_application_role_can_still_end_a_membership_and_an_assignment(
        self, db: Db, rw_engine: Engine, two_orgs: TwoOrgs
    ) -> None:
        with rw_engine.begin() as conn:
            conn.execute(text(SET_ORG), {"org": two_orgs.first})
            conn.execute(text("UPDATE memberships SET ended_at = now()"))
            conn.execute(text("UPDATE org_role_assignments SET revoked_at = now()"))

        # Memberships carry no policy, so the update reached both rows.
        assert db.scalar("SELECT count(*) FROM memberships WHERE ended_at IS NULL") == 0
        assert (
            db.scalar(
                "SELECT count(*) FROM org_role_assignments WHERE revoked_at IS NOT NULL"
            )
            == 1
        )


@dataclass(frozen=True)
class RoleAndGroupRows:
    """Two organizations, each with one row in every custom-role and group table."""

    first: str
    second: str


NEW_TABLES = (
    "org_role_permissions",
    "org_role_changes",
    "org_groups",
    "org_group_members",
)


@pytest.fixture
def role_and_group_rows(db: Db, two_orgs: TwoOrgs) -> RoleAndGroupRows:
    for org, user in (
        (two_orgs.first, two_orgs.alice),
        (two_orgs.second, two_orgs.bob),
    ):
        role_id = str(uuid.uuid7())
        db.execute(
            "INSERT INTO org_roles (id, org_id, name) "
            "VALUES (CAST(:r AS uuid), CAST(:o AS uuid), 'Custom')",
            r=role_id,
            o=org,
        )
        db.execute(
            "INSERT INTO org_role_permissions (id, org_id, role_id, permission) "
            "VALUES (gen_random_uuid(), CAST(:o AS uuid), CAST(:r AS uuid), "
            "'organizations:role.read')",
            o=org,
            r=role_id,
        )
        db.execute(
            "INSERT INTO org_role_changes "
            "(id, org_id, role_id, action, changed_by, diff) VALUES "
            "(gen_random_uuid(), CAST(:o AS uuid), CAST(:r AS uuid), 'created', "
            "CAST(:u AS uuid), '{}'::jsonb)",
            o=org,
            r=role_id,
            u=user,
        )
        group_id = insert_group(db, org)
        insert_group_member(db, org, group_id, user)
    return RoleAndGroupRows(two_orgs.first, two_orgs.second)


@pytest.mark.usefixtures("role_and_group_rows")
class TestRoleAndGroupTables:
    """The custom-role and group tables are isolated like `org_roles`."""

    @pytest.mark.parametrize("table", NEW_TABLES)
    def test_the_owner_sees_both_organizations(self, db: Db, table: str) -> None:
        assert db.scalar(f"SELECT count(*) FROM {table}") == 2

    @pytest.mark.parametrize("table", NEW_TABLES)
    def test_the_application_role_sees_nothing_without_binding(
        self, rw_engine: Engine, table: str
    ) -> None:
        with rw_engine.connect() as conn:
            assert conn.execute(text(f"SELECT count(*) FROM {table}")).scalar() == 0

    @pytest.mark.parametrize("table", NEW_TABLES)
    def test_a_bound_query_without_org_filter_sees_only_its_organization(
        self, rw_engine: Engine, role_and_group_rows: RoleAndGroupRows, table: str
    ) -> None:
        with rw_engine.begin() as conn:
            conn.execute(text(SET_ORG), {"org": role_and_group_rows.first})
            rows = conn.execute(text(f"SELECT DISTINCT org_id FROM {table}")).all()

        assert [str(row.org_id) for row in rows] == [role_and_group_rows.first]

    def test_a_group_for_another_organization_is_refused(
        self, db: Db, rw_engine: Engine, role_and_group_rows: RoleAndGroupRows
    ) -> None:
        with pytest.raises(ProgrammingError, match="row-level security"):
            _bound_run(
                rw_engine,
                role_and_group_rows.first,
                "INSERT INTO org_groups (id, org_id, name) "
                "VALUES (gen_random_uuid(), CAST(:o AS uuid), 'Sneaky')",
                o=role_and_group_rows.second,
            )

        assert db.scalar("SELECT count(*) FROM org_groups") == 2

    def test_a_bound_session_unticks_a_permission_of_its_organization_only(
        self, db: Db, rw_engine: Engine, role_and_group_rows: RoleAndGroupRows
    ) -> None:
        removed = _bound_run(
            rw_engine, role_and_group_rows.first, "DELETE FROM org_role_permissions"
        )

        assert removed == 1
        assert db.scalar("SELECT count(*) FROM org_role_permissions") == 1

    @pytest.mark.parametrize(
        "statement",
        [
            "UPDATE org_role_changes SET reason = 'rewritten'",
            "DELETE FROM org_role_changes",
            "TRUNCATE org_role_changes",
            "DELETE FROM org_groups",
            "TRUNCATE org_groups",
            "DELETE FROM org_group_members",
            "TRUNCATE org_group_members",
        ],
    )
    def test_the_history_cannot_be_rewritten_or_deleted(
        self,
        db: Db,
        rw_engine: Engine,
        role_and_group_rows: RoleAndGroupRows,
        statement: str,
    ) -> None:
        with pytest.raises(ProgrammingError, match="permission denied"):
            _bound_run(rw_engine, role_and_group_rows.first, statement)

        for table in NEW_TABLES:
            assert db.scalar(f"SELECT count(*) FROM {table}") == 2
