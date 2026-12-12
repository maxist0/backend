"""Fixtures of the permissions module's integration tests.

The admin routes sit behind `admin_access`, which answers 404 until the admin
session exists (Roadmap M2.6). `open_admin` replaces it for a test; a test
without it sees the real, closed state.
"""

from collections.abc import Callable
from dataclasses import dataclass

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.contract import admin_access
from tests.helpers import (
    CapturedEmails,
    Db,
    enrol_totp,
    forge_mfa_access_token,
    insert_platform_role,
    register_ok,
    register_verified,
    user_id_of,
)


@dataclass(frozen=True)
class Person:
    """A registered user with an access token of a session with a second factor."""

    username: str
    id: str
    token: str


type PersonFactory = Callable[..., Person]
type EligibleFactory = Callable[[str], str]


async def _admin_session_present() -> None:
    """Stands in for the admin session of Roadmap M2.6."""


@pytest.fixture
def open_admin(app: FastAPI) -> None:
    """Let the admin routes through `admin_access`, as the admin session will."""
    app.dependency_overrides[admin_access] = _admin_session_present


@pytest.fixture
def person(client: TestClient, db: Db) -> PersonFactory:
    """Register a user; with `role` they hold it from an hour ago, open-ended.

    The token carries `amr` with a second factor, so the user needs no TOTP;
    nothing about the account is eligible for a new role (see `eligible`).
    """

    def make(username: str, role: str | None = None) -> Person:
        register_ok(client, username=username)
        user_id = user_id_of(db, username)
        if role is not None:
            insert_platform_role(db, user_id, role)
        return Person(username, user_id, forge_mfa_access_token(user_id))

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
