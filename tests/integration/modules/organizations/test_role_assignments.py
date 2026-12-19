"""Assigning, listing and revoking roles of an organization.

Rules (documentation/organizations.md#rules): nobody changes their own roles;
only owners handle the owner role; the target must be an active member; the
same role does not overlap in time; the last open-ended owner stays.
The check "a role may not hold more than its assigner" cannot be reached with
the four default roles (an owner assigns anything, everyone else is stopped by
`owner_only` first, and the admin holds all that admin, member and guest do);
it is a unit test in `tests/unit/modules/organizations/test_rules.py` until
custom roles exist.

An assignment "starting now" is written with the database clock, so it counts
for the next request (`test_clock_offset.py`); tests that bracket a time use
the database clock too (`db_clock`), never the host's.
"""

import uuid
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from httpx2 import Response

from tests.helpers import (
    Db,
    assert_problem,
    assert_rate_limited,
    assert_replayed,
    audit_events_mentioning,
    bearer,
    db_clock,
    insert_membership,
    insert_org_role_assignment,
    keyed,
    new_idempotency_key,
    org_audit_events,
    pseudonym_of,
)
from tests.integration.modules.organizations.conftest import (
    Account,
    AccountFactory,
    JoinFunction,
    Org,
    OrgFactory,
    Team,
)

RESPONSE_KEYS = {
    "id",
    "role_id",
    "principal_type",
    "user_id",
    "group_id",
    "status",
    "starts_at",
    "ends_at",
    "granted_by",
    "grant_reason",
    "created_at",
    "revoked_at",
    "revoked_by",
    "revoke_reason",
}


def _assign(
    client: TestClient,
    org: Org,
    caller: Account,
    user_id: str,
    role: str,
    headers: dict[str, str] | None = None,
    /,
    **extra: object,
) -> Response:
    """`role` is a default role's key, or an id when it is not a key."""
    role_id = org.roles.get(role, role)
    return client.post(
        f"{org.url}/role-assignments",
        json={"user_id": user_id, "role_id": role_id, **extra},
        headers={**caller.headers, **(headers or {})},
    )


def _revoke(
    client: TestClient,
    org: Org,
    caller: Account,
    assignment_id: str,
    headers: dict[str, str] | None = None,
    /,
    **body: object,
) -> Response:
    return client.post(
        f"{org.url}/role-assignments/{assignment_id}/revoke",
        json=body,
        headers={**caller.headers, **(headers or {})},
    )


def _assignment_of(db: Db, org: Org, user: Account, role: str) -> str:
    """The id of the user's assignment of a default role (there is one)."""
    return str(
        db.scalar(
            "SELECT id FROM org_role_assignments WHERE org_id = CAST(:o AS uuid) "
            "AND principal_id = CAST(:u AS uuid) AND role_id = CAST(:r AS uuid)",
            o=org.id,
            u=user.id,
            r=org.roles[role],
        )
    )


def _row(db: Db, assignment_id: str) -> Mapping[str, object]:
    return db.one(
        "SELECT principal_id, role_id, granted_by, grant_reason, revoked_at, "
        "revoked_by, revoke_reason, lower(valid) AS starts, upper(valid) AS ends "
        "FROM org_role_assignments WHERE id = CAST(:i AS uuid)",
        i=assignment_id,
    )


def _count(db: Db) -> int:
    return int(db.scalar("SELECT count(*) FROM org_role_assignments"))


def _permissions(client: TestClient, org: Org, who: Account) -> list[str]:
    r = client.get(f"{org.url}/members/me/permissions", headers=who.headers)
    assert r.status_code == 200, r.text
    permissions: list[str] = r.json()["permissions"]
    return permissions


def _iso(value: datetime) -> str:
    return value.isoformat()


@pytest.fixture
def second_owner(account: AccountFactory, join: JoinFunction, team: Team) -> Account:
    """Pia owns Acme too, open-ended."""
    pia = account("pia")
    join(team.org, pia, "owner")
    return pia


class TestAssign:
    def test_an_owner_assigns_a_role_and_the_member_holds_it_from_then_on(
        self, client: TestClient, db: Db, team: Team
    ) -> None:
        before = db_clock(db)

        r = _assign(
            client, team.org, team.owner, team.member.id, "admin", reason="covering"
        )

        assert r.status_code == 201, r.text
        assert r.headers["content-type"] == "application/json"
        body = r.json()
        assert set(body) == RESPONSE_KEYS
        assert body["user_id"] == team.member.id
        assert body["role_id"] == team.org.roles["admin"]
        assert (body["status"], body["ends_at"]) == ("active", None)
        assert (body["granted_by"], body["grant_reason"]) == (team.owner.id, "covering")
        assert (body["revoked_at"], body["revoked_by"], body["revoke_reason"]) == (
            None,
            None,
            None,
        )
        started = datetime.fromisoformat(body["starts_at"])
        assert before <= started <= db_clock(db)
        row = _row(db, body["id"])
        assert str(row["principal_id"]) == team.member.id
        assert row["revoked_at"] is None
        assert "organizations:role.assign" in _permissions(
            client, team.org, team.member
        )

    def test_the_new_role_adds_to_the_old_ones(
        self, client: TestClient, team: Team
    ) -> None:
        _assign(client, team.org, team.owner, team.member.id, "admin")

        r = client.get(
            f"{team.org.url}/members/me/permissions", headers=team.member.headers
        )

        assert sorted(r.json()["roles"]) == sorted(
            [team.org.roles["member"], team.org.roles["admin"]]
        )

    def test_the_assignment_is_audited_without_the_free_text(
        self, client: TestClient, db: Db, team: Team
    ) -> None:
        r = _assign(
            client,
            team.org,
            team.owner,
            team.member.id,
            "admin",
            reason="because Carla Nordmann is away",
        )

        [event] = org_audit_events(db, "organizations.role_assigned", team.org.id)
        assert str(event["actor_pseudonym"]) == pseudonym_of(db, team.owner.id)
        assert event["target_ref"] == pseudonym_of(db, team.member.id)
        details = event["details"]
        assert details["assignment_id"] == r.json()["id"]
        assert details["role_id"] == team.org.roles["admin"]
        assert details["starts_at"]
        assert details["ends_at"] is None
        assert event["ip_address"] is not None
        assert audit_events_mentioning(db, "Nordmann") == 0

    def test_an_admin_assigns_a_role_that_holds_no_more_than_their_own(
        self, client: TestClient, team: Team
    ) -> None:
        for role, target in (("guest", team.member), ("admin", team.guest)):
            r = _assign(client, team.org, team.admin, target.id, role)
            assert r.status_code == 201, (role, r.text)

    def test_an_owner_assigns_the_owner_role(
        self, client: TestClient, team: Team
    ) -> None:
        r = _assign(client, team.org, team.owner, team.admin.id, "owner")

        assert r.status_code == 201, r.text
        me = client.get(
            f"{team.org.url}/members/me/permissions", headers=team.admin.headers
        ).json()
        assert team.org.roles["owner"] in me["roles"]

    def test_an_admin_cannot_assign_the_owner_role(
        self, client: TestClient, db: Db, team: Team
    ) -> None:
        before = _count(db)

        r = _assign(client, team.org, team.admin, team.member.id, "owner")

        assert_problem(r, 403, "owner_only")
        assert _count(db) == before

    @pytest.mark.parametrize("role", ["owner", "admin"])
    @pytest.mark.parametrize("caller", ["owner", "admin"])
    def test_nobody_assigns_themselves_a_role(
        self, client: TestClient, db: Db, team: Team, caller: str, role: str
    ) -> None:
        who: Account = getattr(team, caller)
        before = _count(db)

        r = _assign(client, team.org, who, who.id, role)

        assert_problem(r, 403, "own_role_assignment")
        assert _count(db) == before

    def test_an_unknown_role_is_a_404_role_not_found(
        self, client: TestClient, team: Team
    ) -> None:
        r = _assign(client, team.org, team.owner, team.member.id, str(uuid.uuid4()))

        assert_problem(r, 404, "role_not_found")

    def test_a_deleted_role_is_a_404_role_not_found(
        self, client: TestClient, db: Db, team: Team
    ) -> None:
        role_id = str(uuid.uuid4())
        db.execute(
            "INSERT INTO org_roles (id, org_id, name, deleted_at) "
            "VALUES (CAST(:i AS uuid), CAST(:o AS uuid), 'Gone', now())",
            i=role_id,
            o=team.org.id,
        )

        r = _assign(client, team.org, team.owner, team.member.id, role_id)

        assert_problem(r, 404, "role_not_found")

    def test_a_user_who_is_no_member_gets_409_not_a_member(
        self, client: TestClient, db: Db, team: Team
    ) -> None:
        r = _assign(client, team.org, team.owner, team.outsider.id, "member")

        assert_problem(r, 409, "not_a_member")
        assert r.json()["detail"] == "The user is not a member of this organization"
        assert _count(db) == 4

    def test_a_former_member_gets_409_not_a_member(
        self, client: TestClient, db: Db, team: Team
    ) -> None:
        db.execute(
            "UPDATE memberships SET ended_at = now() WHERE user_id = CAST(:u AS uuid)",
            u=team.guest.id,
        )

        r = _assign(client, team.org, team.owner, team.guest.id, "member")

        assert_problem(r, 409, "not_a_member")

    def test_a_member_of_another_organization_only_gets_409_not_a_member(
        self,
        client: TestClient,
        account: AccountFactory,
        found_org: OrgFactory,
        join: JoinFunction,
        team: Team,
    ) -> None:
        other = found_org(account("zed"), "Zeds")
        join(other, team.outsider, "member")

        r = _assign(client, team.org, team.owner, team.outsider.id, "member")

        assert_problem(r, 409, "not_a_member")

    def test_an_unknown_user_gets_409_not_a_member(
        self, client: TestClient, team: Team
    ) -> None:
        r = _assign(client, team.org, team.owner, str(uuid.uuid4()), "member")

        assert_problem(r, 409, "not_a_member")


class TestOverlap:
    def test_the_same_role_twice_is_a_409(
        self, client: TestClient, db: Db, team: Team
    ) -> None:
        assert (
            _assign(client, team.org, team.owner, team.member.id, "admin").status_code
            == 201
        )

        r = _assign(client, team.org, team.owner, team.member.id, "admin")

        assert_problem(r, 409, "role_assignment_overlap")
        assert _count(db) == 5

    def test_a_role_the_member_holds_already_cannot_be_assigned_again(
        self, client: TestClient, team: Team
    ) -> None:
        r = _assign(client, team.org, team.owner, team.member.id, "member")

        assert_problem(r, 409, "role_assignment_overlap")

    def test_ranges_that_overlap_in_part_are_a_409(
        self, client: TestClient, team: Team
    ) -> None:
        base = datetime.now(UTC) + timedelta(days=1)
        first = _assign(
            client,
            team.org,
            team.owner,
            team.guest.id,
            "admin",
            starts_at=_iso(base),
            ends_at=_iso(base + timedelta(days=2)),
        )
        assert first.status_code == 201, first.text

        r = _assign(
            client,
            team.org,
            team.owner,
            team.guest.id,
            "admin",
            starts_at=_iso(base + timedelta(days=1)),
            ends_at=_iso(base + timedelta(days=3)),
        )

        assert_problem(r, 409, "role_assignment_overlap")

    def test_ranges_that_only_touch_do_not_overlap(
        self, client: TestClient, team: Team
    ) -> None:
        """`[a, b)` and `[b, c)` share no instant."""
        a = datetime.now(UTC) + timedelta(days=1)
        b = a + timedelta(days=2)
        c = b + timedelta(days=2)
        first = _assign(
            client,
            team.org,
            team.owner,
            team.guest.id,
            "admin",
            starts_at=_iso(a),
            ends_at=_iso(b),
        )

        second = _assign(
            client,
            team.org,
            team.owner,
            team.guest.id,
            "admin",
            starts_at=_iso(b),
            ends_at=_iso(c),
        )

        assert (first.status_code, second.status_code) == (201, 201)

    def test_another_role_or_another_member_does_not_overlap(
        self, client: TestClient, team: Team
    ) -> None:
        assert (
            _assign(client, team.org, team.owner, team.guest.id, "admin").status_code
            == 201
        )

        other_role = _assign(client, team.org, team.owner, team.guest.id, "owner")
        other_member = _assign(client, team.org, team.owner, team.member.id, "admin")

        assert (other_role.status_code, other_member.status_code) == (201, 201)

    def test_a_revoked_assignment_does_not_block_a_new_one(
        self, client: TestClient, db: Db, team: Team
    ) -> None:
        insert_org_role_assignment(
            db, team.org.id, team.org.roles["admin"], team.guest.id, revoked=True
        )

        r = _assign(client, team.org, team.owner, team.guest.id, "admin")

        assert r.status_code == 201, r.text


class TestValidity:
    def test_a_future_start_schedules_the_role_and_grants_nothing_yet(
        self, client: TestClient, team: Team
    ) -> None:
        start = datetime.now(UTC) + timedelta(days=1)
        end = start + timedelta(days=7)

        r = _assign(
            client,
            team.org,
            team.owner,
            team.guest.id,
            "admin",
            starts_at=_iso(start),
            ends_at=_iso(end),
        )

        assert r.status_code == 201, r.text
        body = r.json()
        assert body["status"] == "scheduled"
        assert datetime.fromisoformat(body["starts_at"]) == start
        assert datetime.fromisoformat(body["ends_at"]) == end
        assert _permissions(client, team.org, team.guest) == []

    def test_a_start_in_the_past_counts_as_now(
        self, client: TestClient, db: Db, team: Team
    ) -> None:
        """The history never claims the role was held before it was assigned.

        Bracketed with the database clock, the clock the start is written with.
        """
        before = db_clock(db)

        r = _assign(
            client,
            team.org,
            team.owner,
            team.guest.id,
            "admin",
            starts_at=_iso(before - timedelta(days=30)),
        )

        assert r.status_code == 201, r.text
        started = datetime.fromisoformat(r.json()["starts_at"])
        assert before <= started <= db_clock(db)

    def test_an_end_in_the_future_without_a_start_is_active_until_then(
        self, client: TestClient, team: Team
    ) -> None:
        end = datetime.now(UTC) + timedelta(hours=2)

        r = _assign(
            client, team.org, team.owner, team.guest.id, "admin", ends_at=_iso(end)
        )

        assert r.status_code == 201, r.text
        assert r.json()["status"] == "active"
        assert datetime.fromisoformat(r.json()["ends_at"]) == end

    @pytest.mark.parametrize(
        "shape",
        [
            ("in-the-past", None, timedelta(days=-1)),
            ("before-the-start", timedelta(days=2), timedelta(days=1)),
            ("equal-to-the-start", timedelta(days=1), timedelta(days=1)),
        ],
        ids=lambda shape: shape[0],
    )
    def test_an_end_that_is_not_after_the_start_is_a_400(
        self,
        client: TestClient,
        db: Db,
        team: Team,
        shape: tuple[str, timedelta | None, timedelta],
    ) -> None:
        _, start_offset, end_offset = shape
        now = datetime.now(UTC)
        extra: dict[str, object] = {"ends_at": _iso(now + end_offset)}
        if start_offset is not None:
            extra["starts_at"] = _iso(now + start_offset)
        before = _count(db)

        r = _assign(client, team.org, team.owner, team.guest.id, "admin", **extra)

        assert_problem(r, 400, "invalid_validity_range")
        assert _count(db) == before

    @pytest.mark.parametrize("field", ["starts_at", "ends_at"])
    def test_a_time_without_a_zone_is_a_422(
        self, client: TestClient, team: Team, field: str
    ) -> None:
        r = _assign(
            client,
            team.org,
            team.owner,
            team.guest.id,
            "admin",
            **{field: "2031-01-01T10:00:00"},
        )

        assert_problem(r, 422, "validation_error")


class TestAssignBody:
    @pytest.mark.parametrize(
        "mutation",
        [
            {"user_id": None},
            {"role_id": None},
            {"user_id": "not-a-uuid"},
            {"role_id": 7},
            {"starts_at": "yesterday"},
            {"ends_at": ["x"]},
            {"reason": "r" * 501},
            {"reason": ["x"]},
            {"reason": "a\x00b"},
            {"unknown": "field"},
            {"org_id": str(uuid.uuid4())},
            {"granted_by": str(uuid.uuid4())},
        ],
        ids=[
            "no-user",
            "no-role",
            "user-not-uuid",
            "role-not-uuid",
            "start-garbage",
            "end-list",
            "reason-too-long",
            "reason-list",
            "reason-nul-byte",
            "extra-field",
            "extra-org-id",
            "extra-granted-by",
        ],
    )
    def test_an_invalid_body_is_a_422_and_writes_nothing(
        self, client: TestClient, db: Db, team: Team, mutation: dict[str, object]
    ) -> None:
        body: dict[str, object] = {
            "user_id": team.guest.id,
            "role_id": team.org.roles["member"],
            **mutation,
        }
        body = {key: value for key, value in body.items() if value is not None}
        before = _count(db)

        r = client.post(
            f"{team.org.url}/role-assignments", json=body, headers=team.owner.headers
        )

        assert_problem(r, 422, "validation_error")
        assert r.json()["errors"]
        assert _count(db) == before

    def test_a_reason_of_500_characters_is_stored(
        self, client: TestClient, db: Db, team: Team
    ) -> None:
        r = _assign(
            client, team.org, team.owner, team.guest.id, "admin", reason="r" * 500
        )

        assert r.status_code == 201, r.text
        assert _row(db, r.json()["id"])["grant_reason"] == "r" * 500

    def test_the_reason_is_optional_and_null_is_accepted(
        self, client: TestClient, team: Team
    ) -> None:
        r = _assign(client, team.org, team.owner, team.guest.id, "admin", reason=None)

        assert r.status_code == 201, r.text
        assert r.json()["grant_reason"] is None

    def test_a_body_that_is_not_json_is_a_422(
        self, client: TestClient, team: Team
    ) -> None:
        r = client.post(
            f"{team.org.url}/role-assignments",
            content=b"{not json",
            headers={**team.owner.headers, "Content-Type": "application/json"},
        )

        assert r.status_code == 422, r.text

    def test_a_member_without_the_permission_is_refused(
        self, client: TestClient, db: Db, team: Team
    ) -> None:
        r = _assign(client, team.org, team.member, team.guest.id, "guest")

        assert_problem(r, 403, "permission_denied")
        assert _count(db) == 4


class TestAssignLimitsAndReplay:
    def test_the_route_is_rate_limited_per_user(
        self, client: TestClient, team: Team
    ) -> None:
        """30 a minute; the 31st is a 429 with `Retry-After`."""
        statuses = {
            _assign(
                client, team.org, team.owner, team.member.id, str(uuid.uuid4())
            ).status_code
            for _ in range(30)
        }

        r = _assign(client, team.org, team.owner, team.member.id, str(uuid.uuid4()))

        assert statuses == {404}
        assert_rate_limited(r, window=60)

    def test_the_limit_is_shared_by_assign_and_revoke_of_one_user(
        self, client: TestClient, team: Team
    ) -> None:
        for _ in range(30):
            _revoke(client, team.org, team.owner, str(uuid.uuid4()))

        r = _assign(client, team.org, team.owner, team.member.id, "admin")

        assert_rate_limited(r, window=60)
        other = _assign(client, team.org, team.admin, team.member.id, "guest")
        assert other.status_code == 201

    def test_a_retry_with_the_same_key_replays_the_201_and_assigns_once(
        self, client: TestClient, db: Db, team: Team
    ) -> None:
        key = new_idempotency_key()
        headers = keyed(key, bearer(team.owner.token))
        url = f"{team.org.url}/role-assignments"
        body = {"user_id": team.guest.id, "role_id": team.org.roles["admin"]}

        first = client.post(url, json=body, headers=headers)
        retry = client.post(url, json=body, headers=headers)

        assert first.status_code == 201, first.text
        assert_replayed(first, retry)
        assert _count(db) == 5
        assert (
            len(org_audit_events(db, "organizations.role_assigned", team.org.id)) == 1
        )

    def test_a_replay_is_checked_again_so_a_lost_role_gets_403(
        self, client: TestClient, db: Db, team: Team
    ) -> None:
        """The permission check runs before the replay: a stored 201 is not a pass."""
        key = new_idempotency_key()
        headers = keyed(key, bearer(team.admin.token))
        url = f"{team.org.url}/role-assignments"
        body = {"user_id": team.guest.id, "role_id": team.org.roles["admin"]}
        first = client.post(url, json=body, headers=headers)
        assert first.status_code == 201
        db.execute(
            "UPDATE org_role_assignments SET revoked_at = now() "
            "WHERE principal_id = CAST(:u AS uuid) AND role_id = CAST(:r AS uuid)",
            u=team.admin.id,
            r=team.org.roles["admin"],
        )

        retry = client.post(url, json=body, headers=headers)

        assert_problem(retry, 403, "permission_denied")
        assert "Idempotent-Replayed" not in retry.headers

    def test_a_replay_after_leaving_the_organization_is_a_404(
        self, client: TestClient, db: Db, team: Team
    ) -> None:
        key = new_idempotency_key()
        headers = keyed(key, bearer(team.admin.token))
        url = f"{team.org.url}/role-assignments"
        body = {"user_id": team.guest.id, "role_id": team.org.roles["admin"]}
        client.post(url, json=body, headers=headers)
        db.execute(
            "UPDATE memberships SET ended_at = now() WHERE user_id = CAST(:u AS uuid)",
            u=team.admin.id,
        )

        retry = client.post(url, json=body, headers=headers)

        assert_problem(retry, 404, "organization_not_found")


class TestRevoke:
    def test_an_admin_revokes_a_role_and_the_holder_loses_it_at_once(
        self, client: TestClient, db: Db, team: Team
    ) -> None:
        mia_role = _assignment_of(db, team.org, team.member, "member")
        url = f"{team.org.url}/members"
        assert client.get(url, headers=team.member.headers).status_code == 200

        r = _revoke(client, team.org, team.admin, mia_role, reason="moved on")

        assert r.status_code == 200, r.text
        body = r.json()
        assert set(body) == RESPONSE_KEYS
        assert (body["id"], body["status"]) == (mia_role, "revoked")
        assert body["revoked_by"] == team.admin.id
        assert body["revoke_reason"] == "moved on"
        assert body["revoked_at"] is not None
        row = _row(db, mia_role)
        assert row["revoked_at"] is not None
        assert str(row["revoked_by"]) == team.admin.id
        assert row["revoke_reason"] == "moved on"
        assert_problem(
            client.get(url, headers=team.member.headers), 403, "permission_denied"
        )
        # The membership itself stays.
        assert client.get(team.org.url, headers=team.member.headers).status_code == 200

    def test_the_revocation_is_audited_without_the_free_text(
        self, client: TestClient, db: Db, team: Team
    ) -> None:
        mia_role = _assignment_of(db, team.org, team.member, "member")

        _revoke(client, team.org, team.admin, mia_role, reason="Carla Nordmann asked")

        [event] = org_audit_events(db, "organizations.role_revoked", team.org.id)
        assert str(event["actor_pseudonym"]) == pseudonym_of(db, team.admin.id)
        assert event["target_ref"] == pseudonym_of(db, team.member.id)
        assert event["details"] == {
            "assignment_id": mia_role,
            "role_id": team.org.roles["member"],
        }
        assert audit_events_mentioning(db, "Nordmann") == 0

    def test_a_scheduled_assignment_is_cancelled_and_keeps_its_range(
        self, client: TestClient, db: Db, team: Team
    ) -> None:
        scheduled = insert_org_role_assignment(
            db, team.org.id, team.org.roles["admin"], team.guest.id, starts="1 hour"
        )
        starts_before = _row(db, scheduled)["starts"]

        r = _revoke(client, team.org, team.owner, scheduled)

        assert r.status_code == 200, r.text
        assert r.json()["status"] == "revoked"
        row = _row(db, scheduled)
        assert row["starts"] == starts_before
        assert row["revoked_at"] is not None

    def test_an_active_assignment_with_a_future_end_ends_now(
        self, client: TestClient, db: Db, team: Team
    ) -> None:
        limited = insert_org_role_assignment(
            db, team.org.id, team.org.roles["guest"], team.member.id, ends="1 day"
        )

        before = db_clock(db)

        r = _revoke(client, team.org, team.admin, limited)

        assert r.status_code == 200, r.text
        assert _row(db, limited)["ends"] is not None
        ended = datetime.fromisoformat(r.json()["ends_at"])
        assert before <= ended <= db_clock(db)

    @pytest.mark.parametrize(
        "shape",
        [("-2 hours", "-1 hour", False), ("-1 hour", None, True)],
        ids=["ended-by-range", "already-revoked"],
    )
    def test_an_assignment_that_is_not_open_is_a_404(
        self,
        client: TestClient,
        db: Db,
        team: Team,
        shape: tuple[str, str | None, bool],
    ) -> None:
        starts, ends, revoked = shape
        closed = insert_org_role_assignment(
            db,
            team.org.id,
            team.org.roles["guest"],
            team.member.id,
            starts=starts,
            ends=ends,
            revoked=revoked,
        )

        r = _revoke(client, team.org, team.owner, closed)

        assert_problem(r, 404, "role_assignment_not_found")

    def test_revoking_twice_is_a_404_the_second_time(
        self, client: TestClient, db: Db, team: Team
    ) -> None:
        mia_role = _assignment_of(db, team.org, team.member, "member")
        assert _revoke(client, team.org, team.admin, mia_role).status_code == 200

        r = _revoke(client, team.org, team.admin, mia_role)

        assert_problem(r, 404, "role_assignment_not_found")
        assert len(org_audit_events(db, "organizations.role_revoked", team.org.id)) == 1

    def test_an_unknown_assignment_is_a_404(
        self, client: TestClient, team: Team
    ) -> None:
        r = _revoke(client, team.org, team.owner, str(uuid.uuid4()))

        assert_problem(r, 404, "role_assignment_not_found")

    @pytest.mark.parametrize("caller", ["owner", "admin"])
    def test_nobody_revokes_their_own_role(
        self, client: TestClient, db: Db, team: Team, caller: str
    ) -> None:
        who: Account = getattr(team, caller)
        own = _assignment_of(db, team.org, who, caller)

        r = _revoke(client, team.org, who, own)

        assert_problem(r, 403, "own_role_assignment")
        assert _row(db, own)["revoked_at"] is None

    def test_an_admin_cannot_revoke_an_owner_role(
        self, client: TestClient, db: Db, team: Team, second_owner: Account
    ) -> None:
        owner_role = _assignment_of(db, team.org, second_owner, "owner")

        r = _revoke(client, team.org, team.admin, owner_role)

        assert_problem(r, 403, "owner_only")
        assert _row(db, owner_role)["revoked_at"] is None

    def test_an_admin_revokes_another_admin(
        self,
        client: TestClient,
        account: AccountFactory,
        join: JoinFunction,
        team: Team,
    ) -> None:
        second = account("ada")
        assignment = join(team.org, second, "admin")
        assert assignment is not None

        r = _revoke(client, team.org, team.admin, assignment)

        assert r.status_code == 200, r.text

    def test_an_owner_revokes_another_permanent_owner(
        self, client: TestClient, db: Db, team: Team, second_owner: Account
    ) -> None:
        r = _revoke(
            client,
            team.org,
            team.owner,
            _assignment_of(db, team.org, second_owner, "owner"),
        )

        assert r.status_code == 200, r.text

    def test_the_last_permanent_owner_assignment_cannot_be_revoked(
        self, client: TestClient, db: Db, account: AccountFactory, team: Team
    ) -> None:
        """Pia owns until tomorrow, so Olga's open-ended assignment is the last one."""
        pia = account("pia")
        insert_membership(db, team.org.id, pia.id)
        insert_org_role_assignment(
            db, team.org.id, team.org.roles["owner"], pia.id, ends="1 day"
        )
        olga_role = _assignment_of(db, team.org, team.owner, "owner")

        r = _revoke(client, team.org, pia, olga_role)

        assert_problem(r, 409, "last_owner")
        assert _row(db, olga_role)["revoked_at"] is None
        assert org_audit_events(db, "organizations.role_revoked", team.org.id) == []

    def test_a_limited_owner_assignment_can_be_revoked_while_a_permanent_one_remains(
        self, client: TestClient, db: Db, account: AccountFactory, team: Team
    ) -> None:
        pia = account("pia")
        insert_membership(db, team.org.id, pia.id)
        limited = insert_org_role_assignment(
            db, team.org.id, team.org.roles["owner"], pia.id, ends="1 day"
        )

        r = _revoke(client, team.org, team.owner, limited)

        assert r.status_code == 200, r.text

    def test_the_owner_role_of_a_member_with_an_end_dated_membership_does_not_count(
        self, client: TestClient, db: Db, account: AccountFactory, team: Team
    ) -> None:
        pia = account("pia")
        insert_membership(db, team.org.id, pia.id, ends="1 day")
        insert_org_role_assignment(db, team.org.id, team.org.roles["owner"], pia.id)
        olga_role = _assignment_of(db, team.org, team.owner, "owner")

        r = _revoke(client, team.org, pia, olga_role)

        assert_problem(r, 409, "last_owner")

    @pytest.mark.parametrize(
        "body",
        [
            {"reason": "r" * 501},
            {"reason": ["x"]},
            {"reason": "a\x00b"},
            {"unknown": 1},
            {"revoked_by": "x"},
        ],
        ids=["too-long", "list", "nul-byte", "extra-field", "extra-revoked-by"],
    )
    def test_an_invalid_body_is_a_422_and_revokes_nothing(
        self, client: TestClient, db: Db, team: Team, body: dict[str, object]
    ) -> None:
        mia_role = _assignment_of(db, team.org, team.member, "member")

        r = _revoke(client, team.org, team.admin, mia_role, **body)

        assert_problem(r, 422, "validation_error")
        assert _row(db, mia_role)["revoked_at"] is None

    def test_a_malformed_assignment_id_is_a_422(
        self, client: TestClient, team: Team
    ) -> None:
        r = _revoke(client, team.org, team.owner, "not-a-uuid")

        assert_problem(r, 422, "validation_error")

    def test_a_reason_of_500_characters_is_stored(
        self, client: TestClient, db: Db, team: Team
    ) -> None:
        mia_role = _assignment_of(db, team.org, team.member, "member")

        r = _revoke(client, team.org, team.admin, mia_role, reason="r" * 500)

        assert r.status_code == 200, r.text
        assert _row(db, mia_role)["revoke_reason"] == "r" * 500

    def test_a_retry_with_the_same_key_replays_the_200_and_revokes_once(
        self, client: TestClient, db: Db, team: Team
    ) -> None:
        mia_role = _assignment_of(db, team.org, team.member, "member")
        headers = keyed(new_idempotency_key())

        first = _revoke(client, team.org, team.admin, mia_role, headers)
        retry = _revoke(client, team.org, team.admin, mia_role, headers)

        assert first.status_code == 200, first.text
        assert_replayed(first, retry)
        assert len(org_audit_events(db, "organizations.role_revoked", team.org.id)) == 1


class TestList:
    def test_the_open_assignments_are_listed_newest_first(
        self, client: TestClient, team: Team
    ) -> None:
        r = client.get(f"{team.org.url}/role-assignments", headers=team.member.headers)

        assert r.status_code == 200, r.text
        body = r.json()
        assert body["next_cursor"] is None
        assert [item["user_id"] for item in body["items"]] == [
            team.guest.id,
            team.member.id,
            team.admin.id,
            team.owner.id,
        ]
        assert all(set(item) == RESPONSE_KEYS for item in body["items"])
        assert {item["status"] for item in body["items"]} == {"active"}

    def test_closed_assignments_are_listed_only_on_request(
        self, client: TestClient, db: Db, team: Team
    ) -> None:
        guest_role = team.org.roles["guest"]
        ended = insert_org_role_assignment(
            db,
            team.org.id,
            guest_role,
            team.member.id,
            starts="-2 hours",
            ends="-1 hour",
        )
        revoked = insert_org_role_assignment(
            db, team.org.id, guest_role, team.admin.id, revoked=True
        )
        scheduled = insert_org_role_assignment(
            db, team.org.id, guest_role, team.owner.id, starts="1 hour"
        )
        url = f"{team.org.url}/role-assignments"

        default = client.get(url, headers=team.admin.headers).json()["items"]
        history = client.get(
            url, params={"include_closed": "true"}, headers=team.admin.headers
        ).json()["items"]

        default_ids = {item["id"] for item in default}
        assert scheduled in default_ids
        assert not {ended, revoked} & default_ids
        statuses = {item["id"]: item["status"] for item in history}
        assert statuses[ended] == "ended"
        assert statuses[revoked] == "revoked"
        assert statuses[scheduled] == "scheduled"
        assert len(history) == 7

    def test_it_filters_by_user_and_by_role(
        self, client: TestClient, team: Team
    ) -> None:
        url = f"{team.org.url}/role-assignments"

        by_user = client.get(
            url, params={"user_id": team.admin.id}, headers=team.owner.headers
        ).json()["items"]
        by_role = client.get(
            url, params={"role_id": team.org.roles["guest"]}, headers=team.owner.headers
        ).json()["items"]

        assert [item["user_id"] for item in by_user] == [team.admin.id]
        assert [item["user_id"] for item in by_role] == [team.guest.id]

    def test_a_filter_for_an_unknown_user_gives_an_empty_page(
        self, client: TestClient, team: Team
    ) -> None:
        r = client.get(
            f"{team.org.url}/role-assignments",
            params={"user_id": str(uuid.uuid4())},
            headers=team.owner.headers,
        )

        assert r.json() == {"items": [], "next_cursor": None}

    def test_the_pages_follow_the_cursor(self, client: TestClient, team: Team) -> None:
        url = f"{team.org.url}/role-assignments"

        first = client.get(url, params={"limit": 3}, headers=team.owner.headers).json()
        second = client.get(
            url,
            params={"limit": 3, "cursor": first["next_cursor"]},
            headers=team.owner.headers,
        ).json()

        assert [i["user_id"] for i in first["items"]] == [
            team.guest.id,
            team.member.id,
            team.admin.id,
        ]
        assert [i["user_id"] for i in second["items"]] == [team.owner.id]
        assert second["next_cursor"] is None

    @pytest.mark.parametrize(
        "params",
        [
            {"limit": 0},
            {"limit": 101},
            {"cursor": "junk"},
            {"user_id": "not-a-uuid"},
            {"role_id": "not-a-uuid"},
            {"include_closed": "maybe"},
        ],
        ids=["zero", "too-big", "bad-cursor", "bad-user", "bad-role", "bad-flag"],
    )
    def test_invalid_query_parameters_are_a_422(
        self, client: TestClient, team: Team, params: dict[str, str | int]
    ) -> None:
        r = client.get(
            f"{team.org.url}/role-assignments",
            params=params,
            headers=team.owner.headers,
        )

        assert_problem(r, 422, "validation_error")

    def test_the_assignments_of_another_organization_are_never_listed(
        self,
        client: TestClient,
        account: AccountFactory,
        found_org: OrgFactory,
        join: JoinFunction,
        team: Team,
    ) -> None:
        zed = account("zed")
        other = found_org(zed, "Zeds")
        join(other, team.admin, "guest")

        mine = client.get(
            f"{team.org.url}/role-assignments",
            params={"include_closed": "true"},
            headers=team.owner.headers,
        ).json()["items"]
        theirs = client.get(
            f"{other.url}/role-assignments", headers=zed.headers
        ).json()["items"]

        assert {item["user_id"] for item in mine} == {
            team.owner.id,
            team.admin.id,
            team.member.id,
            team.guest.id,
        }
        assert {item["user_id"] for item in theirs} == {zed.id, team.admin.id}
        assert not {i["id"] for i in mine} & {i["id"] for i in theirs}
