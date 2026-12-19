"""The caller's roles are resolved once per request.

`get_org_member` checks the membership, binds the session and resolves the
roles and permissions; FastAPI caches a dependency for the request, so a
route with `require_org_permission` and an `OrgMember` parameter shares one
resolution. The resolution is the one query that reads the roles held
directly and through groups together with the ticked permissions of custom
roles (`org_roles` outer-joined to `org_role_permissions`); the tests count
statements on the app's engine, so they hold however the code is arranged.
"""

import uuid
from collections.abc import Generator
from contextlib import contextmanager

import pytest
from fastapi.testclient import TestClient
from prometheus_client import REGISTRY
from sqlalchemy import event

from tests.helpers import ORGS, app_of
from tests.integration.modules.organizations.conftest import Team

RESOLUTION = "FROM org_roles LEFT OUTER JOIN org_role_permissions"
BODY_ASSIGN: dict[str, object] = {
    "user_id": str(uuid.uuid4()),
    "role_id": str(uuid.uuid4()),
}

# method, path below the organization, body, who calls (a default role's holder)
ROUTES = [
    ("GET", "", None),
    ("PATCH", "", {"name": "Renamed"}),
    ("GET", "/members/me/permissions", None),
    ("GET", "/members", None),
    ("DELETE", "/members/{user}", None),
    ("GET", "/roles", None),
    ("GET", "/permissions/catalogue", None),
    ("GET", "/role-assignments", None),
    ("POST", "/role-assignments", BODY_ASSIGN),
    ("POST", "/role-assignments/{user}/revoke", {}),
    ("POST", "/roles", {"name": "Auditor"}),
    ("GET", "/groups", None),
    ("POST", "/groups", {"name": "Team"}),
    (
        "GET",
        "/members/{user}/permissions/explain?permission=organizations:role.read",
        None,
    ),
]
IDS = [
    "get-org",
    "rename",
    "my-permissions",
    "members",
    "remove-member",
    "roles",
    "catalogue",
    "assignments",
    "assign",
    "revoke",
    "create-role",
    "groups",
    "create-group",
    "explain",
]


@contextmanager
def _counting_statements(client: TestClient, fragment: str) -> Generator[list[str]]:
    """Collect the statements the app's engine runs that contain `fragment`."""
    engine = app_of(client).state.engine.sync_engine
    seen: list[str] = []

    def listener(
        _conn: object, _cursor: object, statement: str, *_rest: object
    ) -> None:
        if fragment in statement:
            seen.append(statement)

    event.listen(engine, "before_cursor_execute", listener)
    try:
        yield seen
    finally:
        event.remove(engine, "before_cursor_execute", listener)


@pytest.mark.parametrize(("method", "path", "body"), ROUTES, ids=IDS)
def test_a_request_resolves_the_roles_of_the_caller_exactly_once(
    client: TestClient,
    team: Team,
    method: str,
    path: str,
    body: dict[str, object] | None,
) -> None:
    url = f"{ORGS}/{team.org.id}{path.format(user=uuid.uuid4())}"

    with _counting_statements(client, RESOLUTION) as resolutions:
        r = client.request(method, url, json=body, headers=team.owner.headers)

    assert r.status_code < 500, r.text
    assert len(resolutions) == 1, r.text


def test_a_non_member_is_refused_before_any_resolution(
    client: TestClient, team: Team
) -> None:
    """The membership check comes first; a stranger costs no role query."""
    with _counting_statements(client, RESOLUTION) as resolutions:
        r = client.get(f"{ORGS}/{team.org.id}/roles", headers=team.outsider.headers)

    assert r.status_code == 404
    assert resolutions == []


def test_a_removal_resolves_the_caller_once_and_the_removed_member_once(
    client: TestClient, team: Team
) -> None:
    """The service reads what the removed member holds (the owner-only rule)."""
    with _counting_statements(client, RESOLUTION) as resolutions:
        r = client.delete(
            f"{ORGS}/{team.org.id}/members/{team.member.id}", headers=team.admin.headers
        )

    assert r.status_code == 204, r.text
    assert len(resolutions) == 2


def test_a_member_without_the_permission_costs_one_resolution_and_is_refused(
    client: TestClient, team: Team
) -> None:
    with _counting_statements(client, RESOLUTION) as resolutions:
        r = client.patch(
            f"{ORGS}/{team.org.id}", json={"name": "No"}, headers=team.member.headers
        )

    assert r.status_code == 403
    assert len(resolutions) == 1


def _sample(name: str, **labels: str) -> float:
    return REGISTRY.get_sample_value(name, labels) or 0


class TestMetrics:
    def test_each_resolution_is_timed_in_the_histogram_of_its_scope(
        self, client: TestClient, team: Team
    ) -> None:
        before = _sample("authz_resolve_seconds_count", scope="organization")

        r = client.patch(
            f"{ORGS}/{team.org.id}", json={"name": "Timed"}, headers=team.owner.headers
        )

        assert r.status_code == 200, r.text
        after = _sample("authz_resolve_seconds_count", scope="organization")
        assert after - before == 1

    def test_a_refused_permission_is_counted_per_permission(
        self, client: TestClient, team: Team
    ) -> None:
        name = "organizations:organization.update"
        before = _sample("authz_denied_total", permission=name)

        r = client.patch(
            f"{ORGS}/{team.org.id}", json={"name": "No"}, headers=team.member.headers
        )

        assert r.status_code == 403
        assert _sample("authz_denied_total", permission=name) - before == 1

    def test_a_granted_permission_and_a_non_member_are_not_counted_as_denied(
        self, client: TestClient, team: Team
    ) -> None:
        name = "organizations:organization.update"
        before = _sample("authz_denied_total", permission=name)

        granted = client.patch(
            f"{ORGS}/{team.org.id}", json={"name": "Yes"}, headers=team.owner.headers
        )
        stranger = client.patch(
            f"{ORGS}/{team.org.id}", json={"name": "No"}, headers=team.outsider.headers
        )

        assert (granted.status_code, stranger.status_code) == (200, 404)
        assert _sample("authz_denied_total", permission=name) == before
