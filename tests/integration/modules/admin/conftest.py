"""Fixtures of the admin module's integration tests.

The manifest route needs an admin access token (`admin_access`, ADR 0021). A
`Person` carries a forged one, so a role holder needs no TOTP enrolment; the
sign-in flow itself is tested in `tests/integration/modules/auth/`.
"""

import asyncio
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass

import pytest
from fastapi.testclient import TestClient

from app.core.audit import SYSTEM_ACTOR
from app.core.registry import kill_switch_name
from app.core.runtime import module_enabled, set_flag
from app.modules.admin.admin import AdminTool
from tests.helpers import (
    Db,
    app_of,
    call_in_app,
    forge_admin_access_token,
    insert_platform_role,
    register_ok,
    user_id_of,
)

PROPAGATION_SECONDS = 1.0

GRAFANA = AdminTool(
    key="grafana", label="Grafana", url="http://localhost:3000", icon="logo-grafana"
)
STATUS = AdminTool(key="status", label="Status page", url="https://status.example.com")


@dataclass(frozen=True)
class Person:
    """A registered user with an admin access token."""

    username: str
    id: str
    token: str


type PersonFactory = Callable[..., Person]
type ToolsFactory = Callable[[Sequence[AdminTool]], None]
type SwitchOff = Callable[[str], None]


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
def configure_tools(monkeypatch: pytest.MonkeyPatch) -> ToolsFactory:
    """Replace the declared tools (`TOOLS`) where the service reads them."""

    def configure(tools: Sequence[AdminTool]) -> None:
        monkeypatch.setattr("app.modules.admin.service.TOOLS", tuple(tools))

    return configure


@pytest.fixture
def switch_off(client: TestClient) -> SwitchOff:
    """Switch a module's kill switch off, as an operator would, and wait for it.

    The app's control loop applies the change to its snapshot; the helper
    returns once this process sees it. The kill switch is a row, so the
    truncate before the next test undoes it.
    """

    def switch(module: str) -> None:
        factory = app_of(client).state.session_factory

        async def change() -> bool:
            async with factory() as db:
                await set_flag(
                    db, kill_switch_name(module), enabled=False, actor=SYSTEM_ACTOR
                )
            deadline = time.monotonic() + PROPAGATION_SECONDS
            while time.monotonic() < deadline:
                if not module_enabled(module):
                    return True
                await asyncio.sleep(0.01)
            return False

        assert call_in_app(client, change), f"{module} was not switched off in time"

    return switch
