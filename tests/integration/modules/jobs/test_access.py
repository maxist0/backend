"""Who may call the jobs admin routes.

Every route needs an admin access token (`admin_access`, ADR 0021). The
reads need `jobs:job.read` (`admin`, `support`); every change needs
`jobs:job.manage` (`admin` only), a sensitive permission, so also a second
factor shown within `STEP_UP_MAX_AGE_MINUTES`.
"""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from httpx2 import Response

from app.core import get_settings
from tests.helpers import (
    JOBS,
    Db,
    assert_problem,
    bearer,
    forge_admin_access_token,
    forge_mfa_access_token,
)
from tests.integration.modules.jobs.conftest import REASON, StaffFactory

type Route = tuple[str, str, dict[str, object] | None]

UNKNOWN = uuid.UUID("0193e4a0-0000-7000-8000-00000000dead")
BODY = {"reason": REASON}
# (method, path, body, status for an admin who holds the permission and
# names nothing real)
READ_ROUTES: list[tuple[str, str, int]] = [
    ("GET", "/overview", 200),
    ("GET", "/runs", 200),
    ("GET", f"/runs/{UNKNOWN}", 404),
    ("GET", "/messages/nothing", 404),
    ("GET", "/dead-letters", 200),
    ("GET", "/dead-letters/badge", 200),
    ("GET", f"/dead-letters/{UNKNOWN}", 404),
    ("GET", "/schedules", 200),
    ("GET", "/tasks", 200),
    ("GET", "/admin-jobs", 200),
]
WRITE_ROUTES: list[Route] = [
    ("POST", f"/dead-letters/{UNKNOWN}/replay", BODY),
    ("POST", f"/dead-letters/{UNKNOWN}/discard", BODY),
    ("POST", "/dead-letters/replay", {"task_name": "users.cleanup", **BODY}),
    ("POST", "/schedules/users.cleanup/pause", BODY),
    ("POST", "/schedules/users.cleanup/resume", BODY),
    ("POST", "/schedules/users.cleanup/run", BODY),
    ("POST", "/admin-jobs/none.such/runs", {"params": {}, **BODY}),
]
ALL_ROUTES: list[Route] = [(m, p, None) for m, p, _ in READ_ROUTES] + WRITE_ROUTES


def _call(client: TestClient, route: Route, token: str | None) -> Response:
    method, path, body = route
    headers = bearer(token) if token is not None else {}
    return client.request(method, f"{JOBS}{path}", json=body, headers=headers)


def _nothing_changed(db: Db) -> None:
    for table in ("job_dispatches", "job_pauses"):
        assert db.scalar(f"SELECT count(*) FROM {table}") == 0
    assert (
        db.scalar("SELECT count(*) FROM audit_events WHERE event_type LIKE 'jobs.%'")
        == 0
    )


def _assert_clean_problem(r: Response) -> None:
    assert r.headers["content-type"].startswith("application/problem+json")
    body = r.json()
    assert body["request_id"]
    assert body["request_id"] == r.headers["X-Request-ID"]
    text = r.text.lower()
    for leak in ("traceback", "sqlalchemy", "psycopg", "select ", "redis"):
        assert leak not in text


@pytest.mark.parametrize("route", ALL_ROUTES, ids=lambda r: f"{r[0]} {r[1]}")
class TestAuthentication:
    def test_without_a_token_the_answer_is_401(
        self, client: TestClient, route: Route
    ) -> None:
        r = _call(client, route, None)

        assert_problem(r, 401, "unauthorized")
        _assert_clean_problem(r)

    def test_a_token_of_the_public_api_is_401(
        self, client: TestClient, staff: StaffFactory, route: Route
    ) -> None:
        """The admin audience is required; a public token with `mfa` is not enough."""
        holder = staff(client, "root", "admin")

        r = _call(client, route, forge_mfa_access_token(holder.id))

        assert_problem(r, 401, "unauthorized")

    def test_an_expired_admin_token_is_401(
        self, client: TestClient, staff: StaffFactory, route: Route
    ) -> None:
        holder = staff(client, "root", "admin")
        past = datetime.now(UTC) - timedelta(hours=1)
        expired = forge_admin_access_token(
            holder.id, iat=past, nbf=past, exp=past + timedelta(minutes=5)
        )

        assert_problem(_call(client, route, expired), 401, "unauthorized")

    def test_a_garbage_token_is_401(self, client: TestClient, route: Route) -> None:
        assert_problem(_call(client, route, "not.a.jwt"), 401, "unauthorized")

    def test_without_a_platform_role_the_answer_is_403(
        self, client: TestClient, staff: StaffFactory, route: Route
    ) -> None:
        nobody = staff(client, "nobody")

        r = _call(client, route, nobody.token)

        assert_problem(r, 403, "permission_denied")
        _assert_clean_problem(r)


@pytest.mark.parametrize(("method", "path", "expected"), READ_ROUTES, ids=str)
def test_support_reads_every_page(
    client: TestClient,
    staff: StaffFactory,
    method: str,
    path: str,
    expected: int,
) -> None:
    helper = staff(client, "helper", "support")

    r = _call(client, (method, path, None), helper.token)

    # A 404 is a read that passed the permission and found no such row.
    assert r.status_code == expected, r.text


@pytest.mark.parametrize("route", WRITE_ROUTES, ids=lambda r: f"{r[0]} {r[1]}")
class TestWrites:
    def test_support_changes_nothing(
        self, client: TestClient, db: Db, staff: StaffFactory, route: Route
    ) -> None:
        helper = staff(client, "helper", "support")

        r = _call(client, route, helper.token)

        assert_problem(r, 403, "permission_denied")
        _nothing_changed(db)

    def test_a_change_needs_a_recent_second_factor(
        self, client: TestClient, db: Db, staff: StaffFactory, route: Route
    ) -> None:
        holder = staff(client, "root", "admin")
        shown = datetime.now(UTC) - timedelta(
            minutes=get_settings().STEP_UP_MAX_AGE_MINUTES + 1
        )
        stale = forge_admin_access_token(holder.id, auth_time=shown)

        r = _call(client, route, stale)

        assert_problem(r, 403, "step_up_required")
        _assert_clean_problem(r)
        _nothing_changed(db)

    def test_a_token_that_never_showed_a_second_factor_is_401(
        self, client: TestClient, db: Db, staff: StaffFactory, route: Route
    ) -> None:
        holder = staff(client, "root", "admin")
        no_mfa = forge_admin_access_token(holder.id, amr=["pwd"])

        r = _call(client, route, no_mfa)

        assert_problem(r, 401, "unauthorized")
        _nothing_changed(db)


def test_an_old_second_factor_still_reads(
    client: TestClient, staff: StaffFactory
) -> None:
    holder = staff(client, "root", "admin")
    stale = forge_admin_access_token(
        holder.id, auth_time=datetime.now(UTC) - timedelta(hours=2)
    )

    assert _call(client, ("GET", "/overview", None), stale).status_code == 200
