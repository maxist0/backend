"""Where the admin module's router is mounted (and that it is not in OpenAPI).

The module serves the panel itself, so its admin router sits directly under
`<API_PREFIX>/admin` while every other module's goes under
`<API_PREFIX>/admin/<module>`. No lifespan runs: a guarded route answers 401
before it touches the database or Redis, an unmounted path answers 404.
"""

from collections import Counter
from collections.abc import Sequence

import pytest
from fastapi import APIRouter
from fastapi.routing import iter_route_contexts
from fastapi.testclient import TestClient
from starlette.routing import BaseRoute

from app import main
from app.core import AdminContribution, Module
from app.main import create_app
from app.modules import MODULES
from tests.helpers import SettingsFactory, new_test_client


@pytest.fixture
def client(settings_factory: SettingsFactory) -> TestClient:
    return new_test_client(create_app(settings_factory()))


def test_the_manifest_is_mounted_directly_under_the_admin_prefix(
    client: TestClient,
) -> None:
    r = client.get("/api/v1/admin/manifest")

    assert r.status_code == 401, r.text
    assert r.headers["content-type"] == "application/problem+json"
    assert r.headers["www-authenticate"].startswith("Bearer")


def test_the_module_name_is_not_repeated_in_the_path(client: TestClient) -> None:
    assert client.get("/api/v1/admin/admin/manifest").status_code == 404


def test_the_manifest_follows_the_api_prefix(
    settings_factory: SettingsFactory,
) -> None:
    client = new_test_client(create_app(settings_factory(API_PREFIX="/v9")))

    assert client.get("/v9/admin/manifest").status_code == 401
    assert client.get("/api/v1/admin/manifest").status_code == 404


def test_the_other_modules_keep_their_name_in_the_path(client: TestClient) -> None:
    """Control: the special case is for `admin` only."""
    assert client.get("/api/v1/admin/permissions/me").status_code == 401
    assert client.get("/api/v1/admin/me").status_code == 404


def test_the_manifest_is_not_in_the_public_openapi_document(
    client: TestClient,
) -> None:
    paths = client.get("/openapi.json").json()["paths"]

    assert not any("manifest" in path for path in paths)
    assert not any(path.startswith("/api/v1/admin") for path in paths)


def duplicate_routes(routes: Sequence[BaseRoute]) -> list[tuple[str, str]]:
    """Every `(method, path)` mounted more than once; `*` for a mount.

    Starlette serves the first match, so a later duplicate is shadowed
    without an error.
    """
    seen = Counter(
        (method, context.path or "")
        for context in iter_route_contexts(routes)
        for method in sorted(context.methods or {"*"})
    )
    return sorted(key for key, count in seen.items() if count > 1)


@pytest.mark.parametrize("admin_enabled", [False, True])
def test_no_route_of_the_app_is_mounted_twice(
    settings_factory: SettingsFactory,
    admin_enabled: bool,  # noqa: FBT001 - a pytest parameter
) -> None:
    """With and without the sqladmin mount, the shipped modules never collide."""
    app = create_app(settings_factory(ADMIN_ENABLED=admin_enabled))

    assert duplicate_routes(app.routes) == []


def test_a_module_named_like_an_admin_route_is_caught(
    monkeypatch: pytest.MonkeyPatch, settings_factory: SettingsFactory
) -> None:
    """Probe: a module `manifest` with an admin `GET ""` shadows the manifest."""
    probe_admin = APIRouter()

    @probe_admin.get("")
    async def shadow() -> dict[str, str]:
        return {}

    probe = Module(
        name="manifest",
        router=APIRouter(),
        admin=AdminContribution(router=probe_admin),
    )
    monkeypatch.setattr(main, "MODULES", (*MODULES, probe))

    app = create_app(settings_factory())

    assert duplicate_routes(app.routes) == [("GET", "/api/v1/admin/manifest")]
