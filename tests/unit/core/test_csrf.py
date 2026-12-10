"""`is_same_site_request` and `require_same_site`: the login CSRF guard."""

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core import SameSiteOnly
from app.core.csrf import is_same_site_request
from app.core.errors import register_error_handlers
from tests.helpers import new_test_client

ALLOWED = ["https://app.example.com"]


@pytest.mark.parametrize(
    ("fetch_site", "origin", "expected"),
    [
        # Browsers that send Fetch Metadata.
        ("same-origin", None, True),
        ("none", None, True),
        # A sibling subdomain is not trusted unless its origin is listed.
        ("same-site", "https://status.example.com", False),
        ("same-site", "https://app.example.com", True),
        ("cross-site", "https://evil.example", False),
        ("cross-site", None, False),
        ("something-new", None, False),
        # A trusted origin passes even when the browser calls it cross-site.
        ("cross-site", "https://app.example.com", True),
        # Browsers without Fetch Metadata send Origin on a POST.
        (None, "https://app.example.com", True),
        (None, "https://evil.example", False),
        (None, "null", False),
        # Neither header: not a browser, so no ambient cookie to abuse.
        (None, None, True),
    ],
)
def test_decision(
    fetch_site: str | None, origin: str | None, *, expected: bool
) -> None:
    assert is_same_site_request(fetch_site, origin, ALLOWED) is expected


@pytest.fixture
def client() -> TestClient:
    app = FastAPI()
    register_error_handlers(app)

    @app.post("/sign-in", dependencies=[SameSiteOnly])
    async def sign_in() -> dict[str, str]:  # pyright: ignore[reportUnusedFunction] - registered by the decorator
        return {"status": "ok"}

    return new_test_client(app)


def test_a_cross_site_request_gets_403_problem(client: TestClient) -> None:
    r = client.post("/sign-in", headers={"Sec-Fetch-Site": "cross-site"})

    assert r.status_code == 403
    assert r.headers["content-type"] == "application/problem+json"
    assert r.json()["code"] == "cross_site_request"


def test_a_same_origin_request_passes(client: TestClient) -> None:
    r = client.post("/sign-in", headers={"Sec-Fetch-Site": "same-origin"})

    assert r.status_code == 200
