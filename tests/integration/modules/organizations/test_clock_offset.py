"""A clock offset between the application and the database.

A membership or an assignment that "starts now" is written with the
database's `now()` (`database_now`), the clock every check compares `valid`
with (documentation/organizations.md#checking). The application clock can
therefore be ahead of the database or behind it, as the Docker Desktop VM's
clock is by 100 ms and more, and a new organization is still usable by its
founder at once and a new role counts for its holder at once.

The tests move the Python clock only (`time-machine`) around the write, so the
offset is exact and no test depends on the real one. Tokens are minted with a
past `iat`/`nbf` so the moved clock cannot make them premature.
"""

from datetime import UTC, datetime, timedelta

import pytest
import time_machine
from fastapi.testclient import TestClient

from tests.helpers import ORGS, bearer, forge_access_token, jwt_secret
from tests.integration.modules.organizations.conftest import (
    AccountFactory,
    JoinFunction,
    OrgFactory,
)

OFFSETS = [timedelta(seconds=5), timedelta(seconds=-5)]
OFFSET_IDS = ["app-clock-ahead", "app-clock-behind"]


def _headers(user_id: str) -> dict[str, str]:
    past = datetime.now(UTC) - timedelta(minutes=1)
    return bearer(
        forge_access_token(
            user_id,
            secret=jwt_secret(),
            iat=past,
            nbf=past,
            exp=past + timedelta(minutes=10),
        )
    )


def _app_clock(offset: timedelta) -> time_machine.travel:
    return time_machine.travel(datetime.now(UTC) + offset, tick=False)


@pytest.mark.parametrize("offset", OFFSETS, ids=OFFSET_IDS)
def test_a_new_organization_is_usable_by_its_founder_at_once(
    client: TestClient, account: AccountFactory, offset: timedelta
) -> None:
    olga = account("olga")
    headers = _headers(olga.id)
    with _app_clock(offset):
        created = client.post(ORGS, json={"name": "Acme"}, headers=headers)
    org = f"{ORGS}/{created.json()['id']}"

    read = client.get(org, headers=headers)
    permissions = client.get(f"{org}/members/me/permissions", headers=headers)

    assert created.status_code == 201, created.text
    assert read.status_code == 200, read.text
    assert len(permissions.json()["permissions"]) == 5


@pytest.mark.parametrize("offset", OFFSETS, ids=OFFSET_IDS)
def test_a_role_assigned_just_now_counts_at_once(
    client: TestClient,
    account: AccountFactory,
    found_org: OrgFactory,
    join: JoinFunction,
    offset: timedelta,
) -> None:
    olga, mia = account("olga"), account("mia")
    org = found_org(olga)
    join(org, mia)
    with _app_clock(offset):
        assigned = client.post(
            f"{org.url}/role-assignments",
            json={"user_id": mia.id, "role_id": org.roles["admin"]},
            headers=_headers(olga.id),
        )

    r = client.get(f"{org.url}/members", headers=_headers(mia.id))

    assert assigned.status_code == 201, assigned.text
    assert r.status_code == 200, r.text


@pytest.mark.parametrize("offset", OFFSETS, ids=OFFSET_IDS)
def test_a_start_in_the_past_is_clamped_to_the_database_clock(
    client: TestClient,
    account: AccountFactory,
    found_org: OrgFactory,
    join: JoinFunction,
    offset: timedelta,
) -> None:
    """A past `starts_at` counts as now by the database's reckoning, not the host's."""
    olga, mia = account("olga"), account("mia")
    org = found_org(olga)
    join(org, mia)
    with _app_clock(offset):
        assigned = client.post(
            f"{org.url}/role-assignments",
            json={
                "user_id": mia.id,
                "role_id": org.roles["admin"],
                "starts_at": (datetime.now(UTC) - timedelta(days=1)).isoformat(),
            },
            headers=_headers(olga.id),
        )

    r = client.get(f"{org.url}/members", headers=_headers(mia.id))

    assert assigned.status_code == 201, assigned.text
    assert assigned.json()["status"] == "active"
    assert r.status_code == 200, r.text
