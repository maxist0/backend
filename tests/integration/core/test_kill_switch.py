"""A module's kill switch in the assembled app, switched like an operator would.

Roadmap M0.6 acceptance: switching a module off takes effect without a
restart, and switching it on again restores it.
"""

import asyncio
import time
import uuid
from collections.abc import Iterator

import pytest
from fastapi import APIRouter
from fastapi.testclient import TestClient

from app import main
from app.core import AdminContribution, Module
from app.core.audit import SYSTEM_ACTOR
from app.core.config import get_settings
from app.core.registry import kill_switch_name
from app.core.runtime import clear_flag, module_enabled, set_flag
from app.modules import MODULES
from tests.helpers import (
    app_of,
    bearer,
    call_in_app,
    forge_admin_access_token,
    new_test_client,
)

PROPAGATION_SECONDS = 1.0


def _probe_module() -> Module:
    router = APIRouter(prefix="/kill-probe", tags=["kill-probe"])

    @router.get("/", summary="Probe")
    async def probe() -> list[str]:
        return ["on"]

    admin_router = APIRouter(prefix="/items")

    @admin_router.get("/")
    async def admin_items() -> list[str]:
        return []

    return Module(
        name="kill_probe",
        router=router,
        admin=AdminContribution(router=admin_router),
    )


@pytest.fixture
def probe_client(monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setattr(main, "MODULES", (*MODULES, _probe_module()))
    with new_test_client(main.create_app(get_settings())) as client:
        yield client


def _switch(client: TestClient, *, on: bool) -> bool:
    """Switch `kill_probe` and wait until this app's control loop saw it."""
    factory = app_of(client).state.session_factory
    flag = kill_switch_name("kill_probe")

    async def change() -> bool:
        async with factory() as db:
            if on:
                await clear_flag(db, flag, actor=SYSTEM_ACTOR)
            else:
                await set_flag(db, flag, enabled=False, actor=SYSTEM_ACTOR)
        deadline = time.monotonic() + PROPAGATION_SECONDS
        while time.monotonic() < deadline:
            if module_enabled("kill_probe") is on:
                return True
            await asyncio.sleep(0.01)
        return False

    return call_in_app(client, change)


def test_switching_a_module_off_and_on_again(probe_client: TestClient) -> None:
    assert probe_client.get("/api/v1/kill-probe/").json() == ["on"]

    assert _switch(probe_client, on=False)
    off = probe_client.get("/api/v1/kill-probe/")
    assert off.status_code == 503
    assert off.json()["code"] == "module_disabled"

    assert _switch(probe_client, on=True)
    assert probe_client.get("/api/v1/kill-probe/").json() == ["on"]


def test_the_admin_routes_of_a_switched_off_module_get_no_kill_switch(
    probe_client: TestClient,
) -> None:
    """An admin can still reach the pages of a module that is switched off."""
    assert _switch(probe_client, on=False)
    token = forge_admin_access_token(str(uuid.uuid7()))

    r = probe_client.get("/api/v1/admin/kill_probe/items/", headers=bearer(token))

    assert r.json() == []


def test_only_modules_that_can_be_disabled_document_the_503(
    probe_client: TestClient,
) -> None:
    paths = app_of(probe_client).openapi()["paths"]

    assert "503" in paths["/api/v1/kill-probe/"]["get"]["responses"]
    assert "503" not in paths["/api/v1/auth/login"]["post"]["responses"]
    assert "503" not in paths["/api/v1/users/me"]["get"]["responses"]
