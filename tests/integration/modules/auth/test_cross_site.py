"""Login CSRF: the routes that set or clear the refresh cookie refuse other sites."""

import pytest
from fastapi.testclient import TestClient

from tests.helpers import bearer, login, register_and_login, register_ok

CROSS_SITE = {"Sec-Fetch-Site": "cross-site", "Origin": "https://evil.example"}
# The dev frontend: another port, so another origin, listed in CORS_ORIGINS.
FRONTEND = {"Sec-Fetch-Site": "same-site", "Origin": "http://localhost:5173"}
SIBLING = {"Sec-Fetch-Site": "same-site", "Origin": "http://status.localhost"}


def test_a_cross_site_login_is_refused_without_a_cookie(client: TestClient) -> None:
    register_ok(client, username="alice")

    r = login(client, username="alice", headers=CROSS_SITE)

    assert r.status_code == 403
    assert r.json()["code"] == "cross_site_request"
    assert "set-cookie" not in r.headers


def test_a_login_from_the_frontend_passes(client: TestClient) -> None:
    register_ok(client, username="alice")

    r = login(client, username="alice", headers=FRONTEND)

    assert r.status_code == 200
    assert client.cookies.get("refresh_token")


def test_a_login_from_an_unlisted_sibling_subdomain_is_refused(
    client: TestClient,
) -> None:
    register_ok(client, username="alice")

    r = login(client, username="alice", headers=SIBLING)

    assert r.status_code == 403
    assert "set-cookie" not in r.headers


@pytest.mark.parametrize("path", ["/api/v1/auth/refresh", "/api/v1/auth/logout"])
def test_cookie_routes_refuse_cross_site_requests(
    client: TestClient, path: str
) -> None:
    register_and_login(client)

    r = client.post(path, headers=CROSS_SITE)

    assert r.status_code == 403
    assert r.json()["code"] == "cross_site_request"
    # The session is untouched: the cookie still refreshes.
    assert client.post("/api/v1/auth/refresh").status_code == 200


def test_logout_all_refuses_cross_site_requests(client: TestClient) -> None:
    token = register_and_login(client)

    r = client.post("/api/v1/auth/logout-all", headers={**bearer(token), **CROSS_SITE})

    assert r.status_code == 403
    assert client.post("/api/v1/auth/refresh").status_code == 200
