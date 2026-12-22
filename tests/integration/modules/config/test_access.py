"""Who may call the config admin routes.

Every route needs an admin access token (`admin_access`, ADR 0021). The read
routes need `config:runtime.read` (`admin`, `support`); every change needs
`config:runtime.manage` (`admin`), a sensitive permission, so also a second
factor shown within `STEP_UP_MAX_AGE_MINUTES`.
"""

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from httpx2 import Response

from app.core import get_settings
from tests.helpers import (
    Db,
    assert_problem,
    bearer,
    forge_admin_access_token,
    forge_mfa_access_token,
    stored_log_levels,
)
from tests.integration.modules.config.conftest import (
    CONFIG_ADMIN,
    REASON,
    PersonFactory,
)

type Route = tuple[str, str, dict[str, object] | None]

RESET = {"reason": REASON}
OVERRIDE = "/flags/notes.pinning/overrides/user/0193e4a0-0000-7000-8000-000000000001"
READ_ROUTES: list[Route] = [
    ("GET", "/modules", None),
    ("GET", "/flags", None),
    ("GET", "/flags/notes.pinning/overrides", None),
    ("GET", "/settings", None),
]
WRITE_ROUTES: list[Route] = [
    (
        "PUT",
        "/log-levels/notes",
        {"level": "DEBUG", "ttl_seconds": 60, "reason": REASON},
    ),
    ("POST", "/log-levels/notes/reset", RESET),
    ("PUT", "/kill-switches/notes", {"enabled": False, "reason": REASON}),
    ("PUT", "/flags/notes.pinning", {"enabled": True, "reason": REASON}),
    ("POST", "/flags/notes.pinning/reset", RESET),
    ("PUT", OVERRIDE, {"enabled": True, "reason": REASON}),
    ("POST", f"{OVERRIDE}/reset", RESET),
    ("PUT", "/settings/notes.max_length", {"value": 7, "reason": REASON}),
    ("POST", "/settings/notes.max_length/reset", RESET),
]


def _call(client: TestClient, route: Route, token: str | None) -> Response:
    method, path, body = route
    headers = bearer(token) if token is not None else {}
    return client.request(method, f"{CONFIG_ADMIN}{path}", json=body, headers=headers)


def _nothing_changed(db: Db) -> None:
    assert stored_log_levels()[0] == {}
    for table in ("runtime_flags", "runtime_flag_overrides", "runtime_settings"):
        assert db.scalar(f"SELECT count(*) FROM {table}") == 0
    assert (
        db.scalar("SELECT count(*) FROM audit_events WHERE event_type LIKE 'core.%'")
        == 0
    )


@pytest.mark.parametrize("route", READ_ROUTES + WRITE_ROUTES)
def test_without_a_token_every_route_is_401(client: TestClient, route: Route) -> None:
    assert_problem(_call(client, route, None), 401, "unauthorized")


@pytest.mark.parametrize("route", READ_ROUTES + WRITE_ROUTES)
def test_a_token_of_the_public_api_is_401(
    client: TestClient, person: PersonFactory, route: Route
) -> None:
    """The admin audience is required; a public token with `mfa` is not enough."""
    holder = person("root", "admin")

    r = _call(client, route, forge_mfa_access_token(holder.id))

    assert_problem(r, 401, "unauthorized")


@pytest.mark.parametrize("route", READ_ROUTES + WRITE_ROUTES)
def test_without_a_platform_role_every_route_is_403(
    client: TestClient, person: PersonFactory, route: Route
) -> None:
    nobody = person("nobody")

    assert_problem(_call(client, route, nobody.token), 403, "permission_denied")


@pytest.mark.parametrize("route", READ_ROUTES)
def test_support_reads(client: TestClient, person: PersonFactory, route: Route) -> None:
    helper = person("helper", "support")

    assert _call(client, route, helper.token).status_code == 200


@pytest.mark.parametrize("route", WRITE_ROUTES)
def test_support_changes_nothing(
    client: TestClient, db: Db, person: PersonFactory, route: Route
) -> None:
    helper = person("helper", "support")

    assert_problem(_call(client, route, helper.token), 403, "permission_denied")
    _nothing_changed(db)


@pytest.mark.parametrize("route", WRITE_ROUTES)
def test_a_change_needs_a_recent_second_factor(
    client: TestClient, db: Db, person: PersonFactory, route: Route
) -> None:
    holder = person("root", "admin")
    shown = datetime.now(UTC) - timedelta(
        minutes=get_settings().STEP_UP_MAX_AGE_MINUTES + 1
    )
    stale = forge_admin_access_token(holder.id, auth_time=shown)

    assert_problem(_call(client, route, stale), 403, "step_up_required")
    _nothing_changed(db)


def test_an_old_second_factor_still_reads(
    client: TestClient, person: PersonFactory
) -> None:
    holder = person("root", "admin")
    stale = forge_admin_access_token(
        holder.id, auth_time=datetime.now(UTC) - timedelta(hours=2)
    )

    assert _call(client, READ_ROUTES[0], stale).status_code == 200
