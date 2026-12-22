"""Fixtures of the config module's integration tests.

The app gets a probe module `notes` with flags, runtime settings, a kill
switch and one public route, because no built-in module declares a flag or
a setting. A `Person` carries a forged admin access token with a fresh
`auth_time`, so the sensitive routes pass their step-up.
"""

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient
from httpx2 import Response

from app import main
from app.core import Flag, Module, RuntimeSetting
from app.modules import MODULES
from tests.helpers import (
    Db,
    app_of,
    bearer,
    call_in_app,
    forge_admin_access_token,
    insert_platform_role,
    register_ok,
    user_id_of,
)

CONFIG_ADMIN = "/api/v1/admin/config"
PROBE_ROUTE = "/api/v1/notes-probe"
PROPAGATION_SECONDS = 1.0
REASON_TEXT = "ticket 4711, reported by Carla Nordmann"
REASON = {"category": "incident", "text": REASON_TEXT}


def _probe_module() -> Module:
    router = APIRouter(prefix="/notes-probe", tags=["notes-probe"])

    @router.get("", summary="Probe")
    async def probe() -> list[str]:
        return ["on"]

    return Module(
        name="notes",
        router=router,
        flags=(
            Flag(name="notes.pinning", description="Pin notes", public=True),
            Flag(name="notes.beta", description="Beta", default=True),
        ),
        runtime_settings=(
            RuntimeSetting(
                name="notes.max_length",
                description="Longest note",
                default=500,
                minimum=1,
                maximum=10_000,
            ),
            RuntimeSetting(name="notes.ratio", description="Ratio", default=0.5),
            RuntimeSetting(
                name="notes.mode",
                description="Mode",
                default="plain",
                choices=("plain", "rich"),
            ),
            RuntimeSetting(name="notes.archive", description="Archive", default=False),
        ),
    )


@pytest.fixture
def _probe_modules(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(main, "MODULES", (*MODULES, _probe_module()))


@pytest.fixture
def app(_probe_modules: None, app: FastAPI) -> FastAPI:
    """The root `app` fixture's app, built with the probe module registered last."""
    return app


@dataclass(frozen=True)
class Person:
    """A registered user with an admin access token of a fresh step-up."""

    username: str
    id: str
    token: str


type PersonFactory = Callable[..., Person]
type Call = Callable[..., Response]


@pytest.fixture
def person(client: TestClient, db: Db) -> PersonFactory:
    """Register a user; with `role` they hold it from an hour ago, open-ended."""

    def make(username: str, role: str | None = None) -> Person:
        register_ok(client, username=username)
        user_id = user_id_of(db, username)
        if role is not None:
            insert_platform_role(db, user_id, role)
        return Person(username, user_id, forge_admin_access_token(user_id))

    return make


@pytest.fixture
def admin(person: PersonFactory) -> Person:
    """An `admin`: holds `config:runtime.manage`."""
    return person("root", "admin")


@pytest.fixture
def call(client: TestClient, admin: Person) -> Call:
    """Call a config admin route as `admin`: `call("PUT", "/flags/x", json=...)`."""

    def send(method: str, path: str, **kwargs: Any) -> Response:  # noqa: ANN401 - passed on to httpx
        headers = {**bearer(admin.token), **kwargs.pop("headers", {})}
        return client.request(
            method, f"{CONFIG_ADMIN}{path}", headers=headers, **kwargs
        )

    return send


def wait_until(client: TestClient, check: Callable[[], bool]) -> bool:
    """Whether `check` holds within `PROPAGATION_SECONDS`, on the app's loop."""

    async def poll() -> bool:
        deadline = time.monotonic() + PROPAGATION_SECONDS
        while time.monotonic() < deadline:
            if check():
                return True
            await asyncio.sleep(0.01)
        return False

    return call_in_app(client, poll)


def change_events(db: Db, event_type: str) -> list[dict[str, object]]:
    """The events of `event_type` with their reason text and client address."""
    return [
        dict(row)
        for row in db.rows(
            "SELECT e.actor_type, e.details, p.reason, p.ip_address "
            "FROM audit_events e LEFT JOIN audit_event_pii p ON p.event_id = e.id "
            "WHERE e.event_type = :t ORDER BY e.id",
            t=event_type,
        )
    ]


def session_factory_of(client: TestClient) -> Any:  # noqa: ANN401 - the app's async_sessionmaker
    """The app's session factory."""
    return app_of(client).state.session_factory
