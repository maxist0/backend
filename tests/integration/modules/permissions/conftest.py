"""Fixtures of the permissions module's integration tests.

The admin routes need an admin access token (`admin_access`, ADR 0021). A
`Person` carries a forged one with a fresh `auth_time`, so the sensitive
routes pass their step-up; `test_access.py` signs in for real once.
"""

from collections.abc import Callable
from dataclasses import dataclass

import pytest
from fastapi.testclient import TestClient

from tests.helpers import (
    CapturedEmails,
    Db,
    enrol_totp,
    forge_admin_access_token,
    insert_platform_role,
    register_ok,
    register_verified,
    user_id_of,
)


@dataclass(frozen=True)
class Person:
    """A registered user with an admin access token of a fresh step-up."""

    username: str
    id: str
    token: str


type PersonFactory = Callable[..., Person]
type EligibleFactory = Callable[[str], str]


@pytest.fixture
def person(client: TestClient, db: Db) -> PersonFactory:
    """Register a user; with `role` they hold it from an hour ago, open-ended.

    The token is an admin token with `mfa` in `amr`, so the user needs no
    TOTP; nothing about the account is eligible for a new role (see
    `eligible`).
    """

    def make(username: str, role: str | None = None) -> Person:
        register_ok(client, username=username)
        user_id = user_id_of(db, username)
        if role is not None:
            insert_platform_role(db, user_id, role)
        return Person(username, user_id, forge_admin_access_token(user_id))

    return make


@pytest.fixture
def eligible(
    client: TestClient, db: Db, captured_emails: CapturedEmails
) -> EligibleFactory:
    """Register a user who may get a role (verified, TOTP on); returns the id."""

    def make(username: str) -> str:
        register_verified(client, captured_emails, username)
        enrol_totp(client, username)
        return user_id_of(db, username)

    return make
