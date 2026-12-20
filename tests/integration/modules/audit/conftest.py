"""Fixtures of the audit module's integration tests.

Events are written as the owner (`db`), with the columns the application
may not set (`occurred_at`, the chain), so a test builds exactly the trail
it reads. A `Staff` member carries a forged admin token of a fresh step-up
(`forge_admin_access_token`), like the permissions module's tests.
"""

import json
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime

import pytest
from fastapi.testclient import TestClient

from tests.helpers import (
    Db,
    forge_admin_access_token,
    insert_platform_role,
    register_ok,
    user_id_of,
)

AUDIT_ADMIN = "/api/v1/admin/audit"
EVENTS = f"{AUDIT_ADMIN}/events"
CHAIN = f"{AUDIT_ADMIN}/chain"
VERIFICATIONS = f"{AUDIT_ADMIN}/verifications"


@dataclass(frozen=True)
class Staff:
    """A registered user with an admin token; `role` held from an hour ago."""

    username: str
    id: str
    token: str


type StaffFactory = Callable[..., Staff]


@pytest.fixture
def staff(client: TestClient, db: Db) -> StaffFactory:
    """Register a user; with `role` they hold that platform role now."""

    def make(
        username: str, role: str | None = None, display_name: str | None = None
    ) -> Staff:
        register_ok(client, username=username, display_name=display_name)
        user_id = user_id_of(db, username)
        if role is not None:
            insert_platform_role(db, user_id, role)
        return Staff(username, user_id, forge_admin_access_token(user_id))

    return make


def subject(db: Db, user_id: str) -> str:
    """The user's audit pseudonym, created if it does not exist yet."""
    db.execute(
        "INSERT INTO audit_subjects (pseudonym, user_id) "
        "VALUES (gen_random_uuid(), CAST(:u AS uuid)) ON CONFLICT (user_id) DO NOTHING",
        u=user_id,
    )
    return str(
        db.scalar(
            "SELECT pseudonym FROM audit_subjects WHERE user_id = CAST(:u AS uuid)",
            u=user_id,
        )
    )


def insert_event(  # noqa: PLR0913 - one column each
    db: Db,
    event_type: str,
    *,
    occurred_at: datetime | None = None,
    actor_type: str = "system",
    actor: str | None = None,
    target: str | None = None,
    org_id: str | None = None,
    request_id: str | None = None,
    details: dict[str, object] | None = None,
) -> str:
    """Write an unsealed event as the owner; `actor`, `target` are pseudonyms."""
    event_id = str(uuid.uuid7())
    db.execute(
        "INSERT INTO audit_events (id, occurred_at, actor_type, actor_pseudonym, "
        "org_id, event_type, target_type, target_ref, request_id, details) "
        "VALUES (CAST(:id AS uuid), coalesce(CAST(:at AS timestamptz), now()), "
        ":actor_type, CAST(:actor AS uuid), CAST(:org AS uuid), :type, "
        "CASE WHEN CAST(:target AS text) IS NULL THEN NULL ELSE 'user' END, "
        ":target, :request_id, CAST(:details AS jsonb))",
        id=event_id,
        at=occurred_at,
        actor_type=actor_type,
        actor=actor,
        org=org_id,
        type=event_type,
        target=target,
        request_id=request_id,
        details=json.dumps(details or {}),
    )
    return event_id


def seal_at(db: Db, day: date) -> None:
    """Seal every unsealed event into the chain of `day`; closes the days before."""
    db.execute("SELECT * FROM audit_seal_at(1000, :day)", day=day)
