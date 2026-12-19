"""Fixtures of the organizations module's integration tests.

`join` writes memberships and role assignments as the database owner, which
bypasses row-level security, so a test gets a member without going through an
invitation. Organizations are founded through the API, like a user does, so
the creation rules are in every test's set-up.

`team` is the cast most tests use: one organization with an owner, an admin, a
member and a guest, plus an outsider who belongs to none. `invite` creates an
invitation through the API and reads the token from the mail. `custom_role`
creates a custom role through the API as the owner; `group` writes a group
and its members as the database owner.
"""

import json
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass

import pytest
from fastapi import APIRouter
from fastapi.testclient import TestClient

from app.core import Module, Permission
from app.core.config import get_settings
from app.core.runtime import reload_runtime
from app.modules import MODULES
from tests.helpers import (
    ORGS,
    CapturedEmails,
    Db,
    app_of,
    backdate_starts,
    bearer,
    call_in_app,
    forge_access_token,
    insert_group,
    insert_group_member,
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

    @property
    def email(self) -> str:
        """The address the account registered with."""
        return f"{self.username}@example.com"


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


@dataclass(frozen=True)
class Invited:
    """An invitation created through the API, and the token of its mailed link."""

    id: str
    email: str
    token: str


type AccountFactory = Callable[[str], Account]
type OrgFactory = Callable[..., Org]
type JoinFunction = Callable[..., str | None]
type InviteFunction = Callable[..., Invited]
type VerifyFunction = Callable[[Account], None]
type SettingFunction = Callable[[str, object], None]
type RoleFunction = Callable[..., str]
type GroupFunction = Callable[..., str]

# The one permission only members hold: no default role above them has it, so
# a member then holds more than an admin does.
PROBE_PERMISSION = "probe:thing.use"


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


@pytest.fixture
def verify(db: Db) -> VerifyFunction:
    """Mark an account's address verified, as a clicked verification link does."""

    def make(who: Account) -> None:
        db.execute(
            "UPDATE users SET is_email_verified = true WHERE id = CAST(:u AS uuid)",
            u=who.id,
        )

    return make


@pytest.fixture
def invite(client: TestClient, captured_emails: CapturedEmails) -> InviteFunction:
    """Invite `email` into `org` as `caller`; the token comes from the mail.

    The relay and the mail task run after the request, so the mail is there
    when the call returns.
    """

    def make(org: Org, caller: Account, email: str, role: str = "member") -> Invited:
        r = client.post(
            f"{org.url}/invitations",
            json={"email": email, "role_id": org.roles[role]},
            headers=caller.headers,
        )
        assert r.status_code == 201, r.text
        return Invited(
            r.json()["id"], email, captured_emails.latest_token(email, "invitation")
        )

    return make


@pytest.fixture
def set_setting(client: TestClient, db: Db) -> SettingFunction:
    """Give a runtime setting a value for the running app, as an operator would.

    The next test's app starts from the truncated table, so nothing leaks.
    """

    def make(name: str, value: object) -> None:
        db.execute(
            "INSERT INTO runtime_settings (name, value) VALUES (:n, CAST(:v AS jsonb))",
            n=name,
            v=json.dumps(value),
        )
        call_in_app(
            client, lambda: reload_runtime(app_of(client).state.session_factory)
        )

    return make


@pytest.fixture
def member_holds_more(monkeypatch: pytest.MonkeyPatch) -> None:
    """Add a module whose permission only the default role `member` holds.

    The four default roles never differ like this (an admin holds everything
    a member does), so this is the only way to reach the checks that compare a
    role or a member with the caller's permissions over HTTP. List the fixture
    with `usefixtures` so it runs before the app is built.
    """
    probe = Module(
        name="probe",
        router=APIRouter(),
        permissions=(
            Permission(
                name=PROBE_PERMISSION,
                scope="organization",
                description="Held by members only",
                default_roles=("member",),
            ),
        ),
    )
    monkeypatch.setattr("app.main.MODULES", (*MODULES, probe))


@pytest.fixture
def custom_role(client: TestClient, team: Team) -> RoleFunction:
    """Create a custom role of the team's organization as its owner; returns its id."""

    def make(name: str, *permissions: str, max_holders: int | None = None) -> str:
        r = client.post(
            f"{team.org.url}/roles",
            json={
                "name": name,
                "permissions": list(permissions),
                "max_holders": max_holders,
            },
            headers=team.owner.headers,
        )
        assert r.status_code == 201, r.text
        return str(r.json()["id"])

    return make


@pytest.fixture
def group(db: Db, team: Team) -> GroupFunction:
    """A group of the team's organization with active members; returns its id."""

    def make(name: str, *members: Account) -> str:
        group_id = insert_group(db, team.org.id, name)
        for who in members:
            insert_group_member(db, team.org.id, group_id, who.id)
        return group_id

    return make


@pytest.fixture
def give(db: Db, team: Team) -> Callable[..., str]:
    """Give a user or a group (`group=True`) a role, open-ended from an hour ago."""

    def make(role_id: str, principal: str, *, group: bool = False) -> str:
        return insert_org_role_assignment(
            db,
            team.org.id,
            role_id,
            principal,
            principal_type="group" if group else "user",
        )

    return make
