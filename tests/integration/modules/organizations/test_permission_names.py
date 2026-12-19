"""The permission names custom roles store: the startup report and the rename helper.

Row-level security hides other organizations' `org_role_permissions` from
`app_rw`, so the report reads the distinct names through
`org_role_permission_names()`, a `SECURITY DEFINER` function of the owner with
a fixed `search_path` that only `app_rw` may run. The API logs the unknown
names once when it starts; a failed report does not stop the start. The
rename helper gives an Alembic revision the statements that rename a
permission in every role, a role that holds both names keeping one row.
"""

import json
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.exc import ProgrammingError

from app.core.config import DatabaseRole, Settings, get_settings
from app.main import create_app
from app.modules.organizations import crud, service
from tests.helpers import (
    Db,
    app_of,
    call_in_app,
    insert_membership,
    insert_org_role_assignment,
    insert_organization,
    log_events,
    new_test_client,
)
from tests.integration.modules.organizations.conftest import AccountFactory

MEMBER_READ = "organizations:member.read"
ROLE_READ = "organizations:role.read"
REPORT = "organizations.unknown_permissions"


def _custom_role(db: Db, org_id: str, name: str, *permissions: str) -> str:
    """Write a custom role with ticked names as the owner (no check of the names)."""
    role_id = str(uuid.uuid7())
    db.execute(
        "INSERT INTO org_roles (id, org_id, name) "
        "VALUES (CAST(:id AS uuid), CAST(:o AS uuid), :n)",
        id=role_id,
        o=org_id,
        n=name,
    )
    for permission in permissions:
        db.execute(
            "INSERT INTO org_role_permissions (id, org_id, role_id, permission) "
            "VALUES (gen_random_uuid(), CAST(:o AS uuid), CAST(:r AS uuid), :p)",
            o=org_id,
            r=role_id,
            p=permission,
        )
    return role_id


def _ticked(db: Db, role_id: str) -> list[str]:
    rows = db.rows(
        "SELECT permission FROM org_role_permissions "
        "WHERE role_id = CAST(:r AS uuid) ORDER BY permission",
        r=role_id,
    )
    return [row["permission"] for row in rows]


def _printed(capfd: pytest.CaptureFixture[str], name: str) -> list[dict[str, Any]]:
    """The JSON log lines of event `name` a freshly started app printed.

    Its lifespan configures logging anew, so `caplog` does not see them.
    Any: the values of a log event are whatever the call site logged.
    """
    events = []
    for line in capfd.readouterr().out.splitlines():
        if line.startswith("{") and f'"{name}"' in line:
            event = json.loads(line)
            if event.get("event") == name:
                events.append(event)
    return events


@pytest.fixture
def two_orgs(db: Db, account: AccountFactory) -> tuple[str, str]:
    """Two organizations whose custom roles tick known and unknown names."""
    alice, bob = account("alice"), account("bob")
    first = insert_organization(db, alice.id, "First")
    second = insert_organization(db, bob.id, "Second")
    _custom_role(db, first, "Old", MEMBER_READ, "gone:thing.use")
    _custom_role(db, second, "Older", MEMBER_READ, "lost:item.read")
    return first, second


@pytest.fixture
def ro_engine(test_environment: Settings) -> Iterator[Engine]:
    engine = create_engine(test_environment.database_url(DatabaseRole.READONLY))
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.mark.usefixtures("two_orgs")
class TestNamesFunction:
    def test_the_application_role_reads_the_names_of_every_organization(
        self, rw_engine: Engine
    ) -> None:
        with rw_engine.connect() as conn:
            visible = conn.execute(text("SELECT count(*) FROM org_role_permissions"))
            names = conn.execute(text("SELECT org_role_permission_names()"))

            assert visible.scalar() == 0
            assert sorted(names.scalars()) == sorted(
                [MEMBER_READ, "gone:thing.use", "lost:item.read"]
            )

    def test_it_runs_with_its_owners_rights_and_a_fixed_search_path(
        self, db: Db
    ) -> None:
        row = db.one(
            "SELECT prosecdef, proconfig, pg_get_userbyid(proowner) AS owner "
            "FROM pg_proc WHERE proname = 'org_role_permission_names'"
        )

        assert row["prosecdef"] is True
        assert row["proconfig"] == ["search_path=pg_catalog, pg_temp"]
        assert row["owner"] == DatabaseRole.OWNER.value

    def test_only_the_application_role_may_run_it(self, ro_engine: Engine) -> None:
        with (
            ro_engine.connect() as conn,
            pytest.raises(ProgrammingError, match="permission denied"),
        ):
            conn.execute(text("SELECT org_role_permission_names()"))


class TestReport:
    @pytest.mark.usefixtures("two_orgs")
    def test_the_report_names_what_no_module_declares(
        self, client: TestClient, caplog: pytest.LogCaptureFixture
    ) -> None:
        app = app_of(client)

        async def report() -> list[str]:
            async with app.state.session_factory() as session:
                return await service.report_unknown_permissions(
                    session, app.state.registry
                )

        assert call_in_app(client, report) == ["gone:thing.use", "lost:item.read"]
        [event] = log_events(caplog, REPORT)
        assert (event["names"], event["count"]) == (
            ["gone:thing.use", "lost:item.read"],
            2,
        )
        [record] = [r for r in caplog.records if r.msg is event]
        assert record.levelname == "WARNING"

    def test_known_names_are_not_reported(
        self,
        client: TestClient,
        db: Db,
        account: AccountFactory,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        org = insert_organization(db, account("carol").id)
        _custom_role(db, org, "Fine", MEMBER_READ, ROLE_READ)
        app = app_of(client)

        async def report() -> list[str]:
            async with app.state.session_factory() as session:
                return await service.report_unknown_permissions(
                    session, app.state.registry
                )

        assert call_in_app(client, report) == []
        assert log_events(caplog, REPORT) == []

    @pytest.mark.usefixtures("two_orgs")
    def test_the_api_reports_when_it_starts(
        self, capfd: pytest.CaptureFixture[str]
    ) -> None:
        with new_test_client(create_app(get_settings())):
            pass

        [event] = _printed(capfd, REPORT)
        assert (event["count"], event["level"]) == (2, "warning")
        assert event["names"] == ["gone:thing.use", "lost:item.read"]

    @pytest.mark.usefixtures("two_orgs")
    def test_a_failed_report_does_not_stop_the_start(
        self, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        async def broken(*_args: object) -> list[str]:
            raise ProgrammingError("SELECT", {}, Exception("missing function"))

        monkeypatch.setattr(service, "report_unknown_permissions", broken)

        with new_test_client(create_app(get_settings())) as c:
            assert c.get("/health").status_code == 200

        [event] = _printed(capfd, "organizations.unknown_permissions_failed")
        assert (event["error_type"], event["level"]) == ("ProgrammingError", "error")
        assert "missing function" not in json.dumps(event)


class TestRename:
    def test_the_statements_rename_a_permission_in_every_role(
        self,
        client: TestClient,
        db: Db,
        sync_engine: Engine,
        account: AccountFactory,
    ) -> None:
        holder = account("holder")
        org = insert_organization(db, account("owner").id)
        renamed = _custom_role(db, org, "Renamed", "legacy:thing.use")
        both = _custom_role(db, org, "Both", "legacy:thing.use", MEMBER_READ)
        other = _custom_role(db, org, "Other", ROLE_READ)
        insert_membership(db, org, holder.id)
        insert_org_role_assignment(db, org, renamed, holder.id)

        with sync_engine.begin() as conn:
            for statement in crud.rename_permission_statements(
                "legacy:thing.use", MEMBER_READ
            ):
                conn.execute(statement)

        assert _ticked(db, renamed) == [MEMBER_READ]
        assert _ticked(db, both) == [MEMBER_READ]
        assert _ticked(db, other) == [ROLE_READ]
        r = client.get(
            f"/api/v1/orgs/{org}/members/me/permissions", headers=holder.headers
        )
        assert r.json()["permissions"] == [MEMBER_READ]

    def test_a_name_no_role_holds_changes_nothing(
        self, db: Db, sync_engine: Engine, account: AccountFactory
    ) -> None:
        org = insert_organization(db, account("owner").id)
        role_id = _custom_role(db, org, "Plain", ROLE_READ)

        with sync_engine.begin() as conn:
            for statement in crud.rename_permission_statements("x:y.z", "a:b.c"):
                conn.execute(statement)

        assert _ticked(db, role_id) == [ROLE_READ]
