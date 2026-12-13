"""Fixtures of the organizations module's integration tests.

There is no API to add a member yet (invitations come with M1.2 slice 2), so
`join` writes memberships and role assignments as the database owner, which
bypasses row-level security. Organizations are founded through the API, like a
user does, so the creation rules are in every test's set-up.

`team` is the cast most tests use: one organization with an owner, an admin, a
member and a guest, plus an outsider who belongs to none.
"""

from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from tests.helpers import (
    ORGS,
    Db,
    backdate_starts,
    bearer,
    forge_access_token,
    insert_membership,
    insert_org_role_assignment,
    jwt_secret,
    org_role_id,
    register_ok,
    user_id_of,
)


@dataclass(frozen=True)
class Account:
    """A registered user with a valid access token."""

    username: str
    id: str
    token: str

    @property
    def headers(self) -> dict[str, str]:
        """The `Authorization` header."""
        return bearer(self.token)


@dataclass(frozen=True)
class Org:
    """An organization and the ids of its four default roles by key."""

    id: str
    name: str
    roles: dict[str, str]

    @property
    def url(self) -> str:
        """The organization's path."""
        return f"{ORGS}/{self.id}"


@dataclass(frozen=True)
class Team:
    """One organization with a holder of each default role and an outsider."""

    org: Org
    owner: Account
    admin: Account
    member: Account
    guest: Account
    outsider: Account


@dataclass(frozen=True)
class Duo:
    """The smallest cast: an organization with its owner, and an outsider."""

    org: Org
    owner: Account
    outsider: Account


type AccountFactory = Callable[[str], Account]
type OrgFactory = Callable[..., Org]
type JoinFunction = Callable[..., str | None]


@contextmanager
def _limits_off() -> Generator[None]:
    """`RATE_LIMIT_ENABLED=false` while a test prepares its users.

    Registration is limited per client address; a test with more than a few
    users would be refused. The limits of the routes under test stay on.
    """
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("RATE_LIMIT_ENABLED", "false")
        get_settings.cache_clear()
        try:
            yield
        finally:
            mp.undo()
            get_settings.cache_clear()


@pytest.fixture
def account(client: TestClient, db: Db) -> AccountFactory:
    """Register a user; the token is a plain password session (no second factor)."""

    def make(username: str) -> Account:
        with _limits_off():
            register_ok(client, username=username)
        user_id = user_id_of(db, username)
        return Account(
            username, user_id, forge_access_token(user_id, secret=jwt_secret())
        )

    return make


@pytest.fixture
def found_org(client: TestClient, db: Db) -> OrgFactory:
    """Found an organization through `POST /orgs`; the founder is its owner.

    The founder is a member and an owner from the database clock's now
    (`test_clock_offset.py`). The fixture then moves both starts an hour back:
    the Docker VM's clock steps back by a second every half minute, and a test
    that works for a second after founding would meet a founder who "has not
    started yet" (see `backdate_starts`).
    """

    def make(founder: Account, name: str = "Acme") -> Org:
        r = client.post(ORGS, json={"name": name}, headers=founder.headers)
        assert r.status_code == 201, r.text
        org_id = r.json()["id"]
        backdate_starts(db, org_id)
        roles = {
            key: org_role_id(db, org_id, key)
            for key in ("owner", "admin", "member", "guest")
        }
        return Org(org_id, name, roles)

    return make


@pytest.fixture
def join(db: Db) -> JoinFunction:
    """Make `who` a member of `org` holding the given default roles, open-ended.

    Returns the id of the last assignment written, `None` without roles.
    """

    def make(org: Org, who: Account, *roles: str) -> str | None:
        insert_membership(db, org.id, who.id)
        assignment = None
        for key in roles:
            assignment = insert_org_role_assignment(db, org.id, org.roles[key], who.id)
        return assignment

    return make


@pytest.fixture
def team(account: AccountFactory, found_org: OrgFactory, join: JoinFunction) -> Team:
    """Olga owns Acme; Adam is admin, Mia member, Gus guest; Otto is an outsider."""
    olga = account("olga")
    org = found_org(olga)
    adam, mia, gus, otto = (account(name) for name in ("adam", "mia", "gus", "otto"))
    join(org, adam, "admin")
    join(org, mia, "member")
    join(org, gus, "guest")
    return Team(org, olga, adam, mia, gus, otto)


@pytest.fixture
def duo(account: AccountFactory, found_org: OrgFactory) -> Duo:
    """Olga owns Acme; Otto belongs to nothing."""
    olga = account("olga")
    return Duo(found_org(olga), olga, account("otto"))
