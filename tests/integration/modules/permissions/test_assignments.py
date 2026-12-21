"""Granting, listing and revoking platform roles through the admin API.

The caller of every test here is a superadmin with a second-factor token
(`person("root", "superadmin")`); who may call is tested in `test_access.py`.
Targets come from `eligible`: verified, TOTP on.
"""

import uuid
from datetime import UTC, datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from httpx2 import Response

from tests.helpers import (
    PERMISSIONS_ADMIN,
    PLATFORM_ROLE_ASSIGNMENTS,
    CapturedEmails,
    Db,
    assert_problem,
    assert_rate_limited,
    assert_replayed,
    audit_events,
    audit_events_mentioning,
    bearer,
    db_clock,
    forge_admin_access_token,
    idempotency_rows,
    insert_platform_role,
    keyed,
    new_idempotency_key,
    register_verified,
    user_id_of,
)
from tests.integration.modules.permissions.conftest import (
    EligibleFactory,
    Person,
    PersonFactory,
)

REASON = "covering for Carla Nordmann"
ME = f"{PERMISSIONS_ADMIN}/me"


def _grant(
    client: TestClient,
    caller: Person,
    user_id: str,
    role: str = "admin",
    /,
    **body: object,
) -> Response:
    return client.post(
        PLATFORM_ROLE_ASSIGNMENTS,
        json={"user_id": user_id, "role": role, **body},
        headers=bearer(caller.token),
    )


def _revoke(
    client: TestClient,
    caller: Person,
    assignment_id: str,
    headers: dict[str, str] | None = None,
    /,
    **body: object,
) -> Response:
    return client.post(
        f"{PLATFORM_ROLE_ASSIGNMENTS}/{assignment_id}/revoke",
        json=body,
        headers={**bearer(caller.token), **(headers or {})},
    )


def _list(client: TestClient, caller: Person, **params: str | int) -> Response:
    return client.get(
        PLATFORM_ROLE_ASSIGNMENTS, params=params, headers=bearer(caller.token)
    )


def _count(db: Db) -> int:
    return int(db.scalar("SELECT count(*) FROM platform_role_assignments"))


def _revoked_count(db: Db) -> int:
    return int(
        db.scalar(
            "SELECT count(*) FROM platform_role_assignments "
            "WHERE revoked_at IS NOT NULL"
        )
    )


def _state(db: Db, assignment_id: str) -> dict[str, object]:
    return dict(
        db.one(
            "SELECT valid, revoked_at, revoke_reason FROM platform_role_assignments "
            "WHERE id = CAST(:i AS uuid)",
            i=assignment_id,
        )
    )


def _summary(
    user_id: str, username: str, display_name: str | None = None
) -> dict[str, str | None]:
    return {
        "id": user_id,
        "username": username,
        "display_name": display_name,
        "email": f"{username}@example.com",
    }


def _set_display_name(db: Db, user_id: str, display_name: str) -> None:
    db.execute(
        "UPDATE users SET display_name = :d WHERE id = CAST(:u AS uuid)",
        d=display_name,
        u=user_id,
    )


def _iso(value: datetime) -> str:
    return value.isoformat()


@pytest.fixture
def root(person: PersonFactory) -> Person:
    return person("root", "superadmin")


class TestGrant:
    def test_a_grant_answers_201_and_the_role_counts_from_then_on(
        self, client: TestClient, db: Db, root: Person, eligible: EligibleFactory
    ) -> None:
        bob = eligible("bob")
        before = db_clock(db)

        r = _grant(client, root, bob, "admin", reason="rota")

        assert r.status_code == 201, r.text
        assert r.headers["content-type"] == "application/json"
        assert r.headers["X-Request-ID"]
        body = r.json()
        assert body["user_id"] == bob
        assert (body["role"], body["status"]) == ("admin", "active")
        assert (body["granted_by"], body["grant_reason"]) == (root.id, "rota")
        assert body["ends_at"] is None
        assert (body["revoked_at"], body["revoked_by"], body["revoke_reason"]) == (
            None,
            None,
            None,
        )
        assert before <= datetime.fromisoformat(body["starts_at"]) <= db_clock(db)
        assert body["user"] == _summary(bob, "bob")
        assert body["granted_by_user"] == _summary(root.id, "root")
        assert body["revoked_by_user"] is None
        row = db.one(
            "SELECT id FROM platform_role_assignments WHERE user_id = CAST(:u AS uuid)",
            u=bob,
        )
        assert str(row["id"]) == body["id"]
        # The new holder sees it on the next request.
        me = client.get(ME, headers=bearer(forge_admin_access_token(bob)))
        assert me.json()["roles"] == ["admin"]

    def test_a_grant_is_audited_with_role_and_assignment_but_not_the_free_text(
        self, client: TestClient, db: Db, root: Person, eligible: EligibleFactory
    ) -> None:
        bob = eligible("bob")

        r = _grant(client, root, bob, "support", reason=REASON)

        [event] = audit_events(db, "core.platform_role_granted", "bob")
        assert event["actor_type"] == "admin"
        assert str(event["actor_pseudonym"]) == str(
            db.scalar(
                "SELECT pseudonym FROM audit_subjects WHERE user_id = CAST(:u AS uuid)",
                u=root.id,
            )
        )
        assert event["details"]["assignment_id"] == r.json()["id"]
        assert event["details"]["role"] == "support"
        assert event["ip_address"] is not None
        assert "Nordmann" not in str(event["details"])
        assert audit_events_mentioning(db, "Nordmann") == 0
        stored = db.scalar(
            "SELECT grant_reason FROM platform_role_assignments "
            "WHERE user_id = CAST(:u AS uuid)",
            u=bob,
        )
        assert stored == REASON

    def test_a_future_start_makes_a_scheduled_assignment_that_grants_nothing_yet(
        self, client: TestClient, root: Person, eligible: EligibleFactory
    ) -> None:
        bob = eligible("bob")
        start = datetime.now(UTC) + timedelta(days=1)
        end = start + timedelta(days=7)

        r = _grant(client, root, bob, starts_at=_iso(start), ends_at=_iso(end))

        assert r.status_code == 201, r.text
        body = r.json()
        assert body["status"] == "scheduled"
        assert datetime.fromisoformat(body["starts_at"]) == start
        assert datetime.fromisoformat(body["ends_at"]) == end
        me = client.get(ME, headers=bearer(forge_admin_access_token(bob)))
        assert me.json() == {"roles": [], "permissions": []}

    def test_a_start_in_the_past_counts_as_now(
        self, client: TestClient, db: Db, root: Person, eligible: EligibleFactory
    ) -> None:
        """The history never claims the role was held before it was granted.

        Bracketed with the database clock, the clock the start is written with.
        """
        bob = eligible("bob")
        before = db_clock(db)

        r = _grant(client, root, bob, starts_at=_iso(before - timedelta(days=30)))

        assert r.status_code == 201, r.text
        starts = datetime.fromisoformat(r.json()["starts_at"])
        assert before <= starts <= db_clock(db)
        assert r.json()["status"] == "active"

    def test_an_offset_other_than_utc_is_understood(
        self, client: TestClient, root: Person, eligible: EligibleFactory
    ) -> None:
        bob = eligible("bob")
        start = datetime.now(UTC) + timedelta(days=2)
        local = start.astimezone(timezone(timedelta(hours=2)))

        r = _grant(client, root, bob, starts_at=local.isoformat())

        assert datetime.fromisoformat(r.json()["starts_at"]) == start

    @pytest.mark.parametrize(
        "window",
        [
            {"ends_at": "past"},
            {"starts_at": "future", "ends_at": "before-start"},
            {"starts_at": "future", "ends_at": "start"},
        ],
        ids=["end-in-the-past", "end-before-start", "end-equals-start"],
    )
    def test_the_end_must_be_after_the_start(
        self,
        client: TestClient,
        db: Db,
        root: Person,
        eligible: EligibleFactory,
        window: dict[str, str],
    ) -> None:
        bob = eligible("bob")
        now = datetime.now(UTC)
        start = now + timedelta(days=1)
        points = {
            "past": now - timedelta(hours=1),
            "future": start,
            "before-start": start - timedelta(hours=1),
            "start": start,
        }
        body = {name: _iso(points[value]) for name, value in window.items()}

        r = _grant(client, root, bob, **body)

        assert_problem(r, 400, "invalid_validity_range")
        assert _count(db) == 1  # root's own role only
        assert not audit_events(db, "core.platform_role_granted")

    def test_a_second_grant_of_the_same_role_in_the_same_time_is_a_conflict(
        self, client: TestClient, db: Db, root: Person, eligible: EligibleFactory
    ) -> None:
        bob = eligible("bob")
        assert _grant(client, root, bob).status_code == 201

        r = _grant(client, root, bob)

        assert_problem(r, 409, "platform_role_overlap")
        assert _count(db) == 2
        assert len(audit_events(db, "core.platform_role_granted")) == 1

    def test_another_role_in_the_same_time_is_fine(
        self, client: TestClient, root: Person, eligible: EligibleFactory
    ) -> None:
        bob = eligible("bob")
        assert _grant(client, root, bob, "admin").status_code == 201

        r = _grant(client, root, bob, "support")

        assert r.status_code == 201, r.text

    def test_the_same_role_after_the_first_ends_is_fine(
        self, client: TestClient, root: Person, eligible: EligibleFactory
    ) -> None:
        bob = eligible("bob")
        start = datetime.now(UTC) + timedelta(days=1)
        end = start + timedelta(days=1)
        assert (
            _grant(
                client, root, bob, starts_at=_iso(start), ends_at=_iso(end)
            ).status_code
            == 201
        )

        r = _grant(client, root, bob, starts_at=_iso(end))

        assert r.status_code == 201, r.text

    def test_a_revoked_role_can_be_granted_again(
        self, client: TestClient, root: Person, eligible: EligibleFactory
    ) -> None:
        bob = eligible("bob")
        first = _grant(client, root, bob).json()
        assert _revoke(client, root, first["id"]).status_code == 200

        assert _grant(client, root, bob).status_code == 201

    def test_unknown_user(self, client: TestClient, db: Db, root: Person) -> None:
        r = _grant(client, root, str(uuid.uuid4()))

        assert_problem(r, 404, "user_not_found")
        assert _count(db) == 1

    @pytest.mark.parametrize(
        "statements",
        [
            ["UPDATE users SET is_active = false WHERE id = CAST(:u AS uuid)"],
            ["UPDATE users SET is_email_verified = false WHERE id = CAST(:u AS uuid)"],
            [
                "DELETE FROM mfa_recovery_codes WHERE user_id = CAST(:u AS uuid)",
                "DELETE FROM mfa_methods WHERE user_id = CAST(:u AS uuid)",
            ],
        ],
        ids=["inactive", "unverified", "no-second-factor"],
    )
    def test_an_account_that_cannot_hold_a_role_is_refused(
        self,
        client: TestClient,
        db: Db,
        root: Person,
        eligible: EligibleFactory,
        statements: list[str],
    ) -> None:
        """Each rule on its own: the account was eligible before the statements."""
        bob = eligible("bob")
        for statement in statements:
            db.execute(statement, u=bob)

        r = _grant(client, root, bob)

        assert_problem(r, 409, "platform_role_not_eligible")
        assert _count(db) == 1
        assert not audit_events(db, "core.platform_role_granted")

    def test_a_verified_account_that_never_set_up_a_second_factor_is_refused(
        self,
        client: TestClient,
        db: Db,
        root: Person,
        captured_emails: CapturedEmails,
    ) -> None:
        register_verified(client, captured_emails, "carol")

        r = _grant(client, root, user_id_of(db, "carol"))

        assert_problem(r, 409, "platform_role_not_eligible")
        assert _count(db) == 1

    def test_nobody_grants_themselves_a_role(
        self, client: TestClient, db: Db, root: Person
    ) -> None:
        r = _grant(client, root, root.id, "admin")

        assert_problem(r, 403, "own_platform_role")
        assert _count(db) == 1

    def test_superadmin_is_granted_only_with_the_command_line(
        self, client: TestClient, db: Db, root: Person, eligible: EligibleFactory
    ) -> None:
        bob = eligible("bob")

        r = _grant(client, root, bob, "superadmin")

        assert_problem(r, 422, "validation_error")
        [error] = r.json()["errors"]
        assert error["field"] == "role"
        assert "'admin' or 'support'" in error["message"]
        assert _count(db) == 1
        assert len(audit_events(db, "core.platform_role_granted", "bob")) == 0

    @pytest.mark.parametrize(
        "body",
        [
            {"role": "admin"},
            {"user_id": str(uuid.uuid4())},
            {"user_id": None, "role": "admin"},
            {"user_id": "not-a-uuid", "role": "admin"},
            {"user_id": str(uuid.uuid4()), "role": "owner"},
            {"user_id": str(uuid.uuid4()), "role": "ADMIN"},
            {"user_id": str(uuid.uuid4()), "role": ""},
            {"user_id": str(uuid.uuid4()), "role": None},
            {
                "user_id": str(uuid.uuid4()),
                "role": "admin",
                "starts_at": "2030-01-01T00:00:00",
            },
            {"user_id": str(uuid.uuid4()), "role": "admin", "ends_at": "tomorrow"},
            {"user_id": str(uuid.uuid4()), "role": "admin", "reason": "x" * 501},
            {"user_id": str(uuid.uuid4()), "role": "admin", "reason": 5},
        ],
        ids=[
            "no-user",
            "no-role",
            "null-user",
            "user-not-a-uuid",
            "org-role",
            "uppercase-role",
            "empty-role",
            "null-role",
            "naive-datetime",
            "garbage-datetime",
            "reason-too-long",
            "reason-not-text",
        ],
    )
    def test_malformed_input_is_a_422(
        self, client: TestClient, db: Db, root: Person, body: dict[str, object]
    ) -> None:
        r = client.post(
            PLATFORM_ROLE_ASSIGNMENTS, json=body, headers=bearer(root.token)
        )

        assert_problem(r, 422, "validation_error")
        assert r.headers["content-type"] == "application/problem+json"
        assert r.json()["errors"]
        assert all({"field", "code", "message"} <= set(e) for e in r.json()["errors"])
        assert _count(db) == 1

    @pytest.mark.parametrize(
        "extra",
        [
            {"granted_by": str(uuid.uuid4())},
            {"status": "active"},
            {"revoked_at": "2030-01-01T00:00:00Z"},
            {"is_superuser": True},
        ],
        ids=["granted-by", "status", "revoked-at", "unknown"],
    )
    def test_a_field_the_server_owns_is_rejected(
        self,
        client: TestClient,
        db: Db,
        root: Person,
        eligible: EligibleFactory,
        extra: dict[str, object],
    ) -> None:
        """Mass assignment: the request model forbids extra fields."""
        bob = eligible("bob")

        r = _grant(client, root, bob, **extra)

        assert_problem(r, 422, "validation_error")
        assert _count(db) == 1

    def test_a_reason_of_exactly_500_characters_is_kept(
        self, client: TestClient, db: Db, root: Person, eligible: EligibleFactory
    ) -> None:
        bob = eligible("bob")

        r = _grant(client, root, bob, reason="r" * 500)

        assert r.status_code == 201, r.text
        assert r.json()["grant_reason"] == "r" * 500
        assert (
            db.scalar(
                "SELECT grant_reason FROM platform_role_assignments WHERE role = :r",
                r="admin",
            )
            == "r" * 500
        )

    def test_a_body_that_is_not_json_is_a_422(
        self, client: TestClient, root: Person
    ) -> None:
        r = client.post(
            PLATFORM_ROLE_ASSIGNMENTS,
            content=b"{not json",
            headers={**bearer(root.token), "Content-Type": "application/json"},
        )

        assert r.status_code == 422, r.text

    def test_the_route_is_rate_limited_per_user(
        self, client: TestClient, root: Person
    ) -> None:
        """30 a minute; the 31st is a 429 with `Retry-After`."""
        statuses = [
            _grant(client, root, str(uuid.uuid4())).status_code for _ in range(30)
        ]

        r = _grant(client, root, str(uuid.uuid4()))

        assert set(statuses) == {404}
        assert_rate_limited(r, window=60)

    def test_the_limit_is_shared_by_grant_and_revoke_of_one_user(
        self, client: TestClient, root: Person, person: PersonFactory
    ) -> None:
        other = person("other", "superadmin")
        for _ in range(30):
            _revoke(client, root, str(uuid.uuid4()))

        assert_rate_limited(_grant(client, root, str(uuid.uuid4())), window=60)
        assert _grant(client, other, str(uuid.uuid4())).status_code == 404


class TestIdempotentReplay:
    def test_a_retry_replays_the_201_and_grants_once(
        self, client: TestClient, db: Db, root: Person, eligible: EligibleFactory
    ) -> None:
        bob = eligible("bob")
        key = new_idempotency_key()
        body = {"user_id": bob, "role": "admin"}

        first = client.post(
            PLATFORM_ROLE_ASSIGNMENTS, json=body, headers=keyed(key, bearer(root.token))
        )
        retry = client.post(
            PLATFORM_ROLE_ASSIGNMENTS, json=body, headers=keyed(key, bearer(root.token))
        )

        assert first.status_code == 201, first.text
        assert_replayed(first, retry)
        assert _count(db) == 2
        assert len(audit_events(db, "core.platform_role_granted")) == 1
        (row,) = idempotency_rows(db, key)
        assert row["scope"] == f"user:{root.id}"

    def test_a_retry_of_a_revoke_replays_the_200_and_revokes_once(
        self, client: TestClient, db: Db, root: Person, eligible: EligibleFactory
    ) -> None:
        bob = eligible("bob")
        assignment = _grant(client, root, bob).json()["id"]
        key = new_idempotency_key()

        first = _revoke(client, root, assignment, keyed(key))
        retry = _revoke(client, root, assignment, keyed(key))

        assert first.status_code == 200, first.text
        assert_replayed(first, retry)
        assert len(audit_events(db, "core.platform_role_revoked")) == 1

    def test_a_replay_is_checked_again_so_a_lost_role_gets_no_answer(
        self, client: TestClient, db: Db, root: Person, eligible: EligibleFactory
    ) -> None:
        """The permission check runs before the replay: a stored 201 is not a pass."""
        bob = eligible("bob")
        key = new_idempotency_key()
        body = {"user_id": bob, "role": "admin"}
        first = client.post(
            PLATFORM_ROLE_ASSIGNMENTS, json=body, headers=keyed(key, bearer(root.token))
        )
        assert first.status_code == 201
        db.execute(
            "UPDATE platform_role_assignments SET revoked_at = now() "
            "WHERE user_id = CAST(:u AS uuid)",
            u=root.id,
        )

        retry = client.post(
            PLATFORM_ROLE_ASSIGNMENTS, json=body, headers=keyed(key, bearer(root.token))
        )

        assert_problem(retry, 403, "permission_denied")
        assert "Idempotent-Replayed" not in retry.headers


class TestRevoke:
    def test_revoking_an_active_role_ends_it_now_and_the_holder_loses_access(
        self, client: TestClient, db: Db, root: Person, eligible: EligibleFactory
    ) -> None:
        bob = eligible("bob")
        assignment = _grant(client, root, bob, "support").json()
        bob_token = forge_admin_access_token(bob)
        catalogue = f"{PERMISSIONS_ADMIN}/catalogue"
        assert client.get(catalogue, headers=bearer(bob_token)).status_code == 200
        before = db_clock(db)

        r = _revoke(client, root, assignment["id"], reason="left the team")

        assert r.status_code == 200, r.text
        body = r.json()
        assert body["status"] == "revoked"
        assert body["revoked_by"] == root.id
        assert body["revoked_by_user"] == _summary(root.id, "root")
        assert body["user"] == _summary(bob, "bob")
        assert body["granted_by_user"] == _summary(root.id, "root")
        assert body["revoke_reason"] == "left the team"
        revoked_at = datetime.fromisoformat(body["revoked_at"])
        assert before <= revoked_at <= db_clock(db)
        assert datetime.fromisoformat(body["ends_at"]) == revoked_at
        assert body["starts_at"] == assignment["starts_at"]
        assert_problem(
            client.get(catalogue, headers=bearer(bob_token)), 403, "permission_denied"
        )
        assert_problem(
            _revoke(client, root, assignment["id"]),
            404,
            "platform_role_assignment_not_found",
        )

    def test_revoking_a_scheduled_role_cancels_it_and_keeps_its_dates(
        self, client: TestClient, root: Person, eligible: EligibleFactory
    ) -> None:
        bob = eligible("bob")
        start = datetime.now(UTC) + timedelta(days=1)
        end = start + timedelta(days=1)
        assignment = _grant(
            client, root, bob, starts_at=_iso(start), ends_at=_iso(end)
        ).json()

        r = _revoke(client, root, assignment["id"])

        assert r.status_code == 200, r.text
        assert r.json()["status"] == "revoked"
        assert datetime.fromisoformat(r.json()["starts_at"]) == start
        assert datetime.fromisoformat(r.json()["ends_at"]) == end
        # Granting the same range again is possible: the cancelled one is gone.
        assert (
            _grant(
                client, root, bob, starts_at=_iso(start), ends_at=_iso(end)
            ).status_code
            == 201
        )

    def test_a_revocation_is_audited_without_the_free_text(
        self, client: TestClient, db: Db, root: Person, eligible: EligibleFactory
    ) -> None:
        bob = eligible("bob")
        assignment = _grant(client, root, bob, "admin").json()["id"]

        _revoke(client, root, assignment, reason=REASON)

        [event] = audit_events(db, "core.platform_role_revoked", "bob")
        assert event["actor_type"] == "admin"
        assert event["details"] == {"assignment_id": assignment, "role": "admin"}
        reason = db.scalar(
            "SELECT revoke_reason FROM platform_role_assignments WHERE role = :r",
            r="admin",
        )
        assert reason == REASON
        assert audit_events_mentioning(db, "Nordmann") == 0

    def test_a_revoke_without_a_reason_works(
        self, client: TestClient, root: Person, eligible: EligibleFactory
    ) -> None:
        bob = eligible("bob")
        assignment = _grant(client, root, bob).json()["id"]

        r = _revoke(client, root, assignment)

        assert r.status_code == 200
        assert r.json()["revoke_reason"] is None

    def test_one_role_is_revoked_and_the_others_of_the_user_stay(
        self, client: TestClient, db: Db, root: Person, eligible: EligibleFactory
    ) -> None:
        bob = eligible("bob")
        admin = _grant(client, root, bob, "admin").json()["id"]
        _grant(client, root, bob, "support")

        _revoke(client, root, admin)

        statuses = {
            row["role"]: row["revoked_at"] is not None
            for row in db.rows(
                "SELECT role, revoked_at FROM platform_role_assignments "
                "WHERE user_id = CAST(:u AS uuid)",
                u=bob,
            )
        }
        assert statuses == {"admin": True, "support": False}

    @pytest.mark.parametrize(
        "shape",
        [("-2 hours", "-1 hour", False), ("-1 hour", None, True)],
        ids=["ended", "already-revoked"],
    )
    def test_a_closed_assignment_is_not_found_and_stays_as_it_was(
        self,
        client: TestClient,
        db: Db,
        root: Person,
        person: PersonFactory,
        shape: tuple[str, str | None, bool],
    ) -> None:
        starts, ends, revoked = shape
        carol = person("carol")
        closed = insert_platform_role(
            db, carol.id, "support", starts=starts, ends=ends, revoked=revoked
        )
        before = _state(db, closed)

        r = _revoke(client, root, closed, reason="again")

        assert_problem(r, 404, "platform_role_assignment_not_found")
        assert _state(db, closed) == before

    def test_an_unknown_assignment_is_not_found(
        self, client: TestClient, root: Person
    ) -> None:
        r = _revoke(client, root, str(uuid.uuid4()))

        assert_problem(r, 404, "platform_role_assignment_not_found")

    def test_nobody_revokes_their_own_role(
        self, client: TestClient, db: Db, root: Person
    ) -> None:
        own = insert_platform_role(db, root.id, "admin")
        before = _state(db, own)

        r = _revoke(client, root, own)

        assert_problem(r, 403, "own_platform_role")
        assert _state(db, own) == before

    @pytest.mark.parametrize(
        ("starts", "holder_is_caller"),
        [("-1 hour", False), ("1 day", False), ("-1 hour", True)],
        ids=["active", "scheduled", "own"],
    )
    def test_superadmin_is_revoked_only_with_the_command_line(
        self,
        client: TestClient,
        db: Db,
        root: Person,
        person: PersonFactory,
        starts: str,
        holder_is_caller: bool,  # noqa: FBT001 - a pytest parameter
    ) -> None:
        holder = root.id if holder_is_caller else person("carol").id
        assignment = (
            db.scalar(
                "SELECT id FROM platform_role_assignments "
                "WHERE user_id = CAST(:u AS uuid)",
                u=root.id,
            )
            if holder_is_caller
            else insert_platform_role(db, holder, "superadmin", starts=starts)
        )
        before = _state(db, str(assignment))

        r = _revoke(client, root, str(assignment), reason="no")

        assert_problem(r, 403, "superadmin_cli_only")
        assert _state(db, str(assignment)) == before
        assert _revoked_count(db) == 0
        assert len(audit_events(db, "core.platform_role_revoked")) == 0

    @pytest.mark.parametrize(
        "body",
        [
            {"reason": "x" * 501},
            {"reason": 7},
            {"user_id": str(uuid.uuid4())},
            {"revoked_by": "x"},
        ],
        ids=["too-long", "not-text", "unknown-field", "server-owned-field"],
    )
    def test_malformed_input_is_a_422(
        self,
        client: TestClient,
        db: Db,
        root: Person,
        eligible: EligibleFactory,
        body: dict[str, object],
    ) -> None:
        bob = eligible("bob")
        assignment = _grant(client, root, bob).json()["id"]

        r = _revoke(client, root, assignment, **body)

        assert_problem(r, 422, "validation_error")
        assert _revoked_count(db) == 0

    def test_an_id_that_is_no_uuid_is_a_422(
        self, client: TestClient, root: Person
    ) -> None:
        assert_problem(_revoke(client, root, "not-a-uuid"), 422, "validation_error")

    def test_a_revoke_without_a_body_is_a_422(
        self, client: TestClient, root: Person
    ) -> None:
        r = client.post(
            f"{PLATFORM_ROLE_ASSIGNMENTS}/{uuid.uuid4()}/revoke",
            headers=bearer(root.token),
        )

        assert r.status_code == 422, r.text


class TestList:
    def test_the_default_list_holds_active_and_scheduled_assignments_newest_first(
        self, client: TestClient, db: Db, root: Person, person: PersonFactory
    ) -> None:
        carol = person("carol")
        ended = insert_platform_role(
            db, carol.id, "support", starts="-2 days", ends="-1 day"
        )
        revoked = insert_platform_role(db, carol.id, "support", revoked=True)
        scheduled = insert_platform_role(db, carol.id, "admin", starts="1 day")
        active = insert_platform_role(db, carol.id, "admin")

        r = _list(client, root, user_id=carol.id)

        assert r.status_code == 200, r.text
        items = r.json()["items"]
        assert [item["id"] for item in items] == [active, scheduled]
        assert [item["status"] for item in items] == ["active", "scheduled"]
        assert {ended, revoked}.isdisjoint(item["id"] for item in items)
        assert r.json()["next_cursor"] is None

    def test_include_closed_adds_the_history_with_each_status(
        self, client: TestClient, db: Db, root: Person, person: PersonFactory
    ) -> None:
        carol = person("carol")
        ended = insert_platform_role(
            db, carol.id, "support", starts="-2 days", ends="-1 day"
        )
        revoked = insert_platform_role(db, carol.id, "support", revoked=True)
        scheduled = insert_platform_role(db, carol.id, "admin", starts="1 day")
        active = insert_platform_role(db, carol.id, "admin")

        r = _list(client, root, user_id=carol.id, include_closed="true")

        statuses = {item["id"]: item["status"] for item in r.json()["items"]}
        assert statuses == {
            active: "active",
            scheduled: "scheduled",
            ended: "ended",
            revoked: "revoked",
        }

    def test_the_filters_narrow_by_user_and_by_role(
        self, client: TestClient, db: Db, root: Person, person: PersonFactory
    ) -> None:
        carol = person("carol")
        dave = person("dave")
        carol_admin = insert_platform_role(db, carol.id, "admin")
        insert_platform_role(db, carol.id, "support")
        dave_admin = insert_platform_role(db, dave.id, "admin")

        by_user = _list(client, root, user_id=dave.id).json()["items"]
        by_role = _list(client, root, role="admin").json()["items"]
        both = _list(client, root, user_id=carol.id, role="admin").json()["items"]

        assert [i["id"] for i in by_user] == [dave_admin]
        assert {i["id"] for i in by_role} == {carol_admin, dave_admin}
        assert [i["id"] for i in both] == [carol_admin]

    def test_an_item_shows_who_granted_and_why(
        self, client: TestClient, root: Person, eligible: EligibleFactory
    ) -> None:
        bob = eligible("bob")
        _grant(client, root, bob, "support", reason="rota")

        [item] = _list(client, root, user_id=bob).json()["items"]

        assert item["granted_by"] == root.id
        assert item["grant_reason"] == "rota"
        assert set(item) == {
            "id",
            "user_id",
            "role",
            "status",
            "starts_at",
            "ends_at",
            "granted_by",
            "grant_reason",
            "created_at",
            "revoked_at",
            "revoked_by",
            "revoke_reason",
            "user",
            "granted_by_user",
            "revoked_by_user",
        }
        assert item["user"] == _summary(bob, "bob")
        assert item["granted_by_user"] == _summary(root.id, "root")
        assert item["revoked_by_user"] is None

    def test_an_item_names_the_accounts_with_their_display_names(
        self, client: TestClient, db: Db, root: Person, eligible: EligibleFactory
    ) -> None:
        bob = eligible("bob")
        _set_display_name(db, bob, "Bob Builder")
        _set_display_name(db, root.id, "Root Admin")
        assignment = _grant(client, root, bob, "support").json()
        _revoke(client, root, assignment["id"])

        [item] = _list(client, root, user_id=bob, include_closed="true").json()["items"]

        assert item["user"] == _summary(bob, "bob", "Bob Builder")
        assert item["granted_by_user"] == _summary(root.id, "root", "Root Admin")
        assert item["revoked_by_user"] == _summary(root.id, "root", "Root Admin")

    def test_a_grant_from_the_command_line_names_no_granter(
        self, client: TestClient, db: Db, root: Person, person: PersonFactory
    ) -> None:
        carol = person("carol")
        insert_platform_role(db, carol.id, "support")

        [item] = _list(client, root, user_id=carol.id).json()["items"]

        assert item["user"] == _summary(carol.id, "carol")
        assert (item["granted_by"], item["granted_by_user"]) == (None, None)
        assert (item["revoked_by"], item["revoked_by_user"]) == (None, None)

    def test_a_granter_without_an_account_keeps_the_id_but_no_name(
        self, client: TestClient, db: Db, root: Person, person: PersonFactory
    ) -> None:
        carol = person("carol")
        gone = str(uuid.uuid4())
        assignment = insert_platform_role(db, carol.id, "support", revoked=True)
        db.execute(
            "UPDATE platform_role_assignments SET granted_by = CAST(:g AS uuid), "
            "revoked_by = CAST(:g AS uuid) WHERE id = CAST(:i AS uuid)",
            g=gone,
            i=assignment,
        )

        [item] = _list(client, root, user_id=carol.id, include_closed="true").json()[
            "items"
        ]

        assert (item["granted_by"], item["granted_by_user"]) == (gone, None)
        assert (item["revoked_by"], item["revoked_by_user"]) == (gone, None)
        assert item["user"] == _summary(carol.id, "carol")

    def test_every_item_of_a_page_names_its_own_holder(
        self, client: TestClient, db: Db, root: Person, person: PersonFactory
    ) -> None:
        holders = {p.id: p.username for p in (person("carol"), person("dave"))}
        for user_id in holders:
            insert_platform_role(db, user_id, "support")

        items = _list(client, root, role="support").json()["items"]

        assert {i["user_id"]: i["user"]["username"] for i in items} == holders

    def test_pages_follow_the_cursor_without_gaps_or_repeats(
        self, client: TestClient, db: Db, root: Person, person: PersonFactory
    ) -> None:
        carol = person("carol")
        expected = [
            insert_platform_role(db, carol.id, role)
            for role in ("support", "admin", "superadmin", "support", "admin")
        ]
        expected.reverse()

        seen: list[str] = []
        cursor: str | None = None
        pages = 0
        while True:
            params: dict[str, str | int] = {
                "user_id": carol.id,
                "limit": 2,
                "include_closed": "true",
            }
            if cursor:
                params["cursor"] = cursor
            body = _list(client, root, **params).json()
            seen += [item["id"] for item in body["items"]]
            pages += 1
            cursor = body["next_cursor"]
            if cursor is None:
                break

        assert (seen, pages) == (expected, 3)

    @pytest.mark.parametrize(
        "params",
        [
            {"role": "owner"},
            {"role": "ADMIN"},
            {"user_id": "not-a-uuid"},
            {"include_closed": "perhaps"},
            {"limit": 0},
            {"limit": 101},
            {"cursor": "forged"},
        ],
        ids=["org-role", "case", "user", "bool", "limit-low", "limit-high", "cursor"],
    )
    def test_a_bad_query_is_a_422(
        self, client: TestClient, root: Person, params: dict[str, str | int]
    ) -> None:
        r = _list(client, root, **params)

        assert_problem(r, 422, "validation_error")
        assert "forged" not in r.text


class TestDetail:
    def _get(self, client: TestClient, token: str, assignment_id: str) -> Response:
        return client.get(
            f"{PLATFORM_ROLE_ASSIGNMENTS}/{assignment_id}", headers=bearer(token)
        )

    def test_it_answers_the_item_of_the_list(
        self, client: TestClient, root: Person, eligible: EligibleFactory
    ) -> None:
        bob = eligible("bob")
        granted = _grant(client, root, bob, "support", reason="rota").json()

        r = self._get(client, root.token, granted["id"])

        assert r.status_code == 200, r.text
        [listed] = _list(client, root, user_id=bob).json()["items"]
        assert r.json() == listed
        assert r.json()["user"] == _summary(bob, "bob")

    @pytest.mark.parametrize(
        "shape",
        [
            ("-1 hour", None, True, "revoked"),
            ("-2 days", "-1 day", False, "ended"),
            ("1 day", None, False, "scheduled"),
        ],
        ids=["revoked", "ended", "scheduled"],
    )
    def test_a_closed_or_scheduled_assignment_is_shown_with_its_status(
        self,
        client: TestClient,
        db: Db,
        root: Person,
        person: PersonFactory,
        shape: tuple[str, str | None, bool, str],
    ) -> None:
        """`shape` is start, end (database intervals from now), revoked, status."""
        starts, ends, revoked, status = shape
        carol = person("carol")
        assignment = insert_platform_role(
            db, carol.id, "support", starts=starts, ends=ends, revoked=revoked
        )

        r = self._get(client, root.token, assignment)

        assert r.status_code == 200, r.text
        assert (r.json()["id"], r.json()["status"]) == (assignment, status)

    def test_support_may_read_it(
        self, client: TestClient, db: Db, person: PersonFactory
    ) -> None:
        helper = person("helper", "support")
        assignment = insert_platform_role(db, helper.id, "support")

        assert self._get(client, helper.token, assignment).status_code == 200

    def test_an_unknown_assignment_is_a_404(
        self, client: TestClient, root: Person
    ) -> None:
        r = self._get(client, root.token, str(uuid.uuid4()))

        assert_problem(r, 404, "platform_role_assignment_not_found")

    def test_an_id_that_is_no_uuid_is_a_422(
        self, client: TestClient, root: Person
    ) -> None:
        assert_problem(self._get(client, root.token, "nope"), 422, "validation_error")

    def test_without_a_token_it_is_a_401(
        self, client: TestClient, db: Db, root: Person
    ) -> None:
        assignment = insert_platform_role(db, root.id, "support")

        r = client.get(f"{PLATFORM_ROLE_ASSIGNMENTS}/{assignment}")

        assert r.status_code == 401, r.text

    def test_without_a_platform_role_it_is_a_403(
        self, client: TestClient, db: Db, root: Person, person: PersonFactory
    ) -> None:
        nobody = person("nobody")
        assignment = insert_platform_role(db, root.id, "support")

        r = self._get(client, nobody.token, assignment)

        assert_problem(r, 403, "permission_denied")
