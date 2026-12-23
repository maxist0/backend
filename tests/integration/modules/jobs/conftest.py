"""Fixtures of the jobs module's integration tests.

`probe_modules` and `stack` add the probe module `jobsprobe` to the app; they
are opt-in, so tests without them see the built-in modules only. `staff`
registers a user and gives them a platform role; its token carries a fresh
second factor, so the sensitive routes pass their step-up.
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import pytest
from fastapi.testclient import TestClient
from httpx2 import Response

from tests.helpers import (
    JOBS,
    Db,
    bearer,
    forge_admin_access_token,
    insert_platform_role,
    register_ok,
    user_id_of,
)
from tests.jobs_harness import (  # noqa: F401 - pytest finds fixtures by name in the conftest
    probe_modules,
    probe_state,
    stack,
    worker,
)

REASON_TEXT = "ticket 4711, reported by Carla Nordmann"
REASON = {"category": "incident", "text": REASON_TEXT}


@dataclass(frozen=True)
class Staff:
    """A registered user with an admin access token of a fresh step-up."""

    username: str
    id: str
    token: str


type StaffFactory = Callable[..., Staff]
type Call = Callable[..., Response]


@pytest.fixture
def staff(db: Db) -> StaffFactory:
    """Register a user on `client`; with `role` they hold it from an hour ago."""

    def make(client: TestClient, username: str, role: str | None = None) -> Staff:
        register_ok(client, username=username)
        user_id = user_id_of(db, username)
        if role is not None:
            insert_platform_role(db, user_id, role)
        return Staff(username, user_id, forge_admin_access_token(user_id))

    return make


def caller(client: TestClient, who: Staff) -> Call:
    """Call a jobs admin route as `who`: `call("GET", "/overview")`."""

    def send(method: str, path: str, **kwargs: Any) -> Response:  # noqa: ANN401 - passed on to httpx
        headers = {**bearer(who.token), **kwargs.pop("headers", {})}
        return client.request(method, f"{JOBS}{path}", headers=headers, **kwargs)

    return send
