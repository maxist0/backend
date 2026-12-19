"""Holder limits of roles and handing a role over (transfer).

A role with `max_holders` counts the user assignments whose ranges overlap the
new one, under a row lock on the role; a full role answers 409
`role_limit_reached`, also when an invitation would add a holder. A transfer
ends the giver's assignment and starts the receiver's at the same instant, in
one transaction: the holder hands over their own role without
`organizations:role.assign` (owner decision of 2026-12-19); anyone else needs
it and the rules of assigning. Rules:
documentation/organizations.md#transferring-a-role.
"""

from collections.abc import Callable
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from httpx2 import Response

from tests.helpers import (
    INVITATIONS,
    Db,
    assert_problem,
    assert_replayed,
    backdate_starts,
    db_clock,
    insert_invitation,
    insert_membership,
    insert_org_role_assignment,
    keyed,
    new_idempotency_key,
    org_audit_events,
    run_parallel,
)
from tests.integration.modules.organizations.conftest import (
    PROBE_PERMISSION,
    Account,
    AccountFactory,
    RoleFunction,
    Team,
    VerifyFunction,
)

MEMBER_READ = "organizations:member.read"
ROLE_READ = "organizations:role.read"
type Give = Callable[..., str]


def _assign(
    client: TestClient, team: Team, user: Account, role_id: str, **extra: object
) -> Response:
    return client.post(
        f"{team.org.url}/role-assignments",
        json={"user_id": user.id, "role_id": role_id, **extra},
        headers=team.owner.headers,
    )


def _transfer(
    client: TestClient,
    team: Team,
    caller: Account,
    role_id: str,
    giver: Account,
    receiver: Account,
    headers: dict[str, str] | None = None,
    /,
    **extra: object,
) -> Response:
    return client.post(
        f"{team.org.url}/roles/{role_id}/transfer",
        json={"from_user_id": giver.id, "to_user_id": receiver.id, **extra},
        headers={**caller.headers, **(headers or {})},
    )


def _holders(db: Db, role_id: str) -> list[str]:
    rows = db.rows(
        "SELECT principal_id FROM org_role_assignments "
        "WHERE role_id = CAST(:r AS uuid) AND revoked_at IS NULL "
        "AND valid @> now() ORDER BY principal_id",
        r=role_id,
    )
    return [str(row["principal_id"]) for row in rows]


def _permissions(client: TestClient, team: Team, who: Account) -> list[str]:
    r = client.get(f"{team.org.url}/members/me/permissions", headers=who.headers)
    assert r.status_code == 200, r.text
    return list(r.json()["permissions"])


class TestHolderLimit:
    def test_a_full_role_refuses_another_holder(
        self, client: TestClient, team: Team, custom_role: RoleFunction
    ) -> None:
        role_id = custom_role("Treasurer", MEMBER_READ, max_holders=1)

        first = _assign(client, team, team.member, role_id)
        second = _assign(client, team, team.guest, role_id)

        assert first.status_code == 201, first.text
        assert_problem(second, 409, "role_limit_reached")

    def test_a_range_after_the_holders_end_is_free(
        self, client: TestClient, db: Db, team: Team, custom_role: RoleFunction
    ) -> None:
        role_id = custom_role("Treasurer", max_holders=1)
        insert_org_role_assignment(
            db, team.org.id, role_id, team.member.id, ends="1 day"
        )
        now = db_clock(db)

        overlapping = _assign(
            client,
            team,
            team.guest,
            role_id,
            starts_at=(now + timedelta(hours=12)).isoformat(),
        )
        after = _assign(
            client,
            team,
            team.guest,
            role_id,
            starts_at=(now + timedelta(days=2)).isoformat(),
        )

        assert_problem(overlapping, 409, "role_limit_reached")
        assert after.status_code == 201, after.text
        assert after.json()["status"] == "scheduled"

    def test_a_revoked_or_ended_holder_frees_the_place(
        self, client: TestClient, db: Db, team: Team, custom_role: RoleFunction
    ) -> None:
        role_id = custom_role("Treasurer", max_holders=1)
        insert_org_role_assignment(
            db, team.org.id, role_id, team.member.id, revoked=True
        )
        insert_org_role_assignment(
            db, team.org.id, role_id, team.admin.id, starts="-2 hours", ends="-1 hour"
        )

        assert _assign(client, team, team.guest, role_id).status_code == 201

    @pytest.mark.parametrize("attempt", range(3))
    def test_two_assignments_at_once_never_overfill_the_role(
        self,
        client: TestClient,
        db: Db,
        team: Team,
        custom_role: RoleFunction,
        attempt: int,
    ) -> None:
        """The role row lock serialises the count; one request wins."""
        role_id = custom_role("Treasurer", max_holders=1)
        people = [team.member, team.guest]

        results = run_parallel(2, lambda i: _assign(client, team, people[i], role_id))

        statuses = sorted(r.status_code for r in results)
        assert statuses == [201, 409], (attempt, [r.text for r in results])
        assert len(_holders(db, role_id)) == 1

    def test_an_invitation_to_a_full_role_is_refused_and_stays_open(
        self,
        client: TestClient,
        db: Db,
        team: Team,
        custom_role: RoleFunction,
        verify: VerifyFunction,
    ) -> None:
        role_id = custom_role("Treasurer", max_holders=1)
        insert_org_role_assignment(db, team.org.id, role_id, team.member.id)
        otto = team.outsider
        verify(otto)
        invitation = insert_invitation(
            db, team.org.id, otto.email, role_id, team.owner.id, token="tok-1"
        )

        r = client.post(
            f"{INVITATIONS}/accept", json={"token": "tok-1"}, headers=otto.headers
        )

        assert_problem(r, 409, "role_limit_reached")
        assert (
            db.scalar(
                "SELECT ended_at FROM invitations WHERE id = CAST(:i AS uuid)",
                i=invitation,
            )
            is None
        )
        assert (
            db.scalar(
                "SELECT count(*) FROM memberships WHERE user_id = CAST(:u AS uuid)",
                u=otto.id,
            )
            == 0
        )


class TestTransfer:
    def test_the_holder_hands_over_their_own_role_without_role_assign(
        self,
        client: TestClient,
        db: Db,
        team: Team,
        custom_role: RoleFunction,
        give: Give,
    ) -> None:
        role_id = custom_role("Treasurer", MEMBER_READ, max_holders=1)
        given = give(role_id, team.guest.id)

        r = _transfer(
            client, team, team.guest, role_id, team.guest, team.member, reason="Leave"
        )

        assert r.status_code == 200, r.text
        ended, started = r.json()["ended"], r.json()["started"]
        assert (ended["id"], ended["status"], ended["user_id"]) == (
            given,
            "ended",
            team.guest.id,
        )
        assert (started["user_id"], started["status"], started["grant_reason"]) == (
            team.member.id,
            "active",
            "Leave",
        )
        assert started["starts_at"] == ended["ends_at"]
        assert started["ends_at"] is None
        assert _holders(db, role_id) == [team.member.id]
        assert _permissions(client, team, team.guest) == []

    def test_the_transfer_is_audited_for_both_sides(
        self,
        client: TestClient,
        db: Db,
        team: Team,
        custom_role: RoleFunction,
        give: Give,
    ) -> None:
        role_id = custom_role("Treasurer")
        given = give(role_id, team.guest.id)

        r = _transfer(client, team, team.admin, role_id, team.guest, team.member)

        started = r.json()["started"]["id"]
        [out] = org_audit_events(db, "organizations.role_transferred", team.org.id)
        assert out["details"]["assignment_id"] == given
        assert out["details"]["to_assignment_id"] == started
        assert out["details"]["role_id"] == role_id
        assigned = org_audit_events(db, "organizations.role_assigned", team.org.id)
        assert assigned[-1]["details"]["assignment_id"] == started

    def test_a_manager_with_role_assign_hands_over_someone_elses_role(
        self,
        client: TestClient,
        db: Db,
        team: Team,
        custom_role: RoleFunction,
        give: Give,
    ) -> None:
        role_id = custom_role("Treasurer", MEMBER_READ)
        give(role_id, team.guest.id)

        r = _transfer(client, team, team.admin, role_id, team.guest, team.member)

        assert r.status_code == 200, r.text
        assert _holders(db, role_id) == [team.member.id]
        assert r.json()["started"]["granted_by"] == team.admin.id

    def test_a_scheduled_transfer_keeps_the_giver_until_then(
        self,
        client: TestClient,
        db: Db,
        account: AccountFactory,
        team: Team,
        custom_role: RoleFunction,
        give: Give,
    ) -> None:
        role_id = custom_role("Treasurer", MEMBER_READ, max_holders=1)
        give(role_id, team.guest.id)
        at = db_clock(db) + timedelta(days=1)

        r = _transfer(
            client,
            team,
            team.owner,
            role_id,
            team.guest,
            team.member,
            at=at.isoformat(),
        )

        assert r.status_code == 200, r.text
        ended, started = r.json()["ended"], r.json()["started"]
        assert (ended["status"], started["status"]) == ("active", "scheduled")
        assert ended["ends_at"] == started["starts_at"]
        assert _holders(db, role_id) == [team.guest.id]
        assert MEMBER_READ in _permissions(client, team, team.guest)
        # The place stays taken in the meantime and afterwards.
        late = account("late")
        insert_membership(db, team.org.id, late.id)
        assert_problem(_assign(client, team, late, role_id), 409, "role_limit_reached")

    def test_a_start_in_the_past_means_now(
        self,
        client: TestClient,
        db: Db,
        team: Team,
        custom_role: RoleFunction,
        give: Give,
    ) -> None:
        role_id = custom_role("Treasurer")
        give(role_id, team.guest.id)
        past = db_clock(db) - timedelta(days=3)

        r = _transfer(
            client,
            team,
            team.owner,
            role_id,
            team.guest,
            team.member,
            at=past.isoformat(),
        )

        assert r.status_code == 200, r.text
        assert r.json()["started"]["status"] == "active"
        backdate_starts(db, team.org.id)
        assert MEMBER_READ not in _permissions(client, team, team.guest)

    def test_the_receiver_gets_the_rest_of_a_limited_assignment(
        self, client: TestClient, db: Db, team: Team, custom_role: RoleFunction
    ) -> None:
        role_id = custom_role("Treasurer")
        insert_org_role_assignment(
            db, team.org.id, role_id, team.guest.id, ends="30 days"
        )
        planned_end = db.scalar(
            "SELECT upper(valid) FROM org_role_assignments "
            "WHERE role_id = CAST(:r AS uuid)",
            r=role_id,
        )

        r = _transfer(client, team, team.owner, role_id, team.guest, team.member)

        assert r.status_code == 200, r.text
        assert datetime.fromisoformat(r.json()["started"]["ends_at"]) == planned_end

    def test_an_owner_hands_the_owner_role_over(
        self, client: TestClient, db: Db, team: Team
    ) -> None:
        owner_role = team.org.roles["owner"]

        r = _transfer(client, team, team.owner, owner_role, team.owner, team.admin)

        assert r.status_code == 200, r.text
        assert _holders(db, owner_role) == [team.admin.id]

    def test_a_scheduled_transfer_of_the_only_owner_is_refused(
        self, client: TestClient, db: Db, team: Team
    ) -> None:
        at = db_clock(db) + timedelta(days=1)

        r = _transfer(
            client,
            team,
            team.owner,
            team.org.roles["owner"],
            team.owner,
            team.admin,
            at=at.isoformat(),
        )

        assert_problem(r, 409, "last_owner")
        assert _holders(db, team.org.roles["owner"]) == [team.owner.id]

    def test_an_admin_does_not_hand_over_the_owner_role(
        self, client: TestClient, team: Team
    ) -> None:
        r = _transfer(
            client, team, team.admin, team.org.roles["owner"], team.owner, team.member
        )

        assert_problem(r, 403, "owner_only")

    @pytest.mark.usefixtures("member_holds_more")
    def test_a_manager_does_not_hand_over_a_role_above_them(
        self, client: TestClient, team: Team, custom_role: RoleFunction, give: Give
    ) -> None:
        role_id = custom_role("Probing", PROBE_PERMISSION)
        give(role_id, team.guest.id)

        r = _transfer(client, team, team.admin, role_id, team.guest, team.member)

        assert_problem(r, 403, "role_exceeds_own_permissions")

    def test_someone_who_neither_holds_nor_assigns_is_refused(
        self, client: TestClient, team: Team, custom_role: RoleFunction, give: Give
    ) -> None:
        role_id = custom_role("Treasurer")
        give(role_id, team.guest.id)

        r = _transfer(client, team, team.member, role_id, team.guest, team.admin)

        assert_problem(r, 403, "permission_denied")

    def test_a_manager_does_not_hand_a_role_to_themselves(
        self, client: TestClient, team: Team, custom_role: RoleFunction, give: Give
    ) -> None:
        role_id = custom_role("Treasurer")
        give(role_id, team.guest.id)

        r = _transfer(client, team, team.admin, role_id, team.guest, team.admin)

        assert_problem(r, 403, "own_role_assignment")

    def test_giver_and_receiver_must_differ(
        self, client: TestClient, team: Team, custom_role: RoleFunction, give: Give
    ) -> None:
        role_id = custom_role("Treasurer")
        give(role_id, team.guest.id)

        r = _transfer(client, team, team.guest, role_id, team.guest, team.guest)

        assert_problem(r, 400, "invalid_transfer")

    def test_a_giver_who_does_not_hold_the_role_is_a_409(
        self, client: TestClient, team: Team, custom_role: RoleFunction
    ) -> None:
        role_id = custom_role("Treasurer")

        r = _transfer(client, team, team.guest, role_id, team.guest, team.member)

        assert_problem(r, 409, "not_role_holder")

    def test_a_receiver_who_is_no_member_is_a_409(
        self, client: TestClient, team: Team, custom_role: RoleFunction, give: Give
    ) -> None:
        role_id = custom_role("Treasurer")
        give(role_id, team.guest.id)

        r = _transfer(client, team, team.guest, role_id, team.guest, team.outsider)

        assert_problem(r, 409, "not_a_member")

    def test_a_receiver_who_holds_the_role_already_is_a_409(
        self, client: TestClient, team: Team, custom_role: RoleFunction, give: Give
    ) -> None:
        role_id = custom_role("Pair")
        give(role_id, team.guest.id)
        give(role_id, team.member.id)

        r = _transfer(client, team, team.guest, role_id, team.guest, team.member)

        assert_problem(r, 409, "role_assignment_overlap")

    def test_an_unknown_role_is_a_404_and_a_bad_body_a_422(
        self, client: TestClient, team: Team, custom_role: RoleFunction
    ) -> None:
        role_id = custom_role("Treasurer")

        unknown = _transfer(
            client, team, team.owner, team.outsider.id, team.guest, team.member
        )
        bad = client.post(
            f"{team.org.url}/roles/{role_id}/transfer",
            json={"from_user_id": team.guest.id},
            headers=team.owner.headers,
        )

        assert_problem(unknown, 404, "role_not_found")
        assert_problem(bad, 422, "validation_error")

    def test_a_retry_replays_and_a_retry_by_someone_no_longer_allowed_is_refused(
        self,
        client: TestClient,
        db: Db,
        team: Team,
        custom_role: RoleFunction,
        give: Give,
    ) -> None:
        """The guard sits before `Idempotent`, so a replay is authorised again."""
        role_id = custom_role("Treasurer")
        give(role_id, team.guest.id)
        key = new_idempotency_key()

        first = _transfer(
            client, team, team.admin, role_id, team.guest, team.member, keyed(key)
        )
        retry = _transfer(
            client, team, team.admin, role_id, team.guest, team.member, keyed(key)
        )
        db.execute(
            "UPDATE org_role_assignments SET revoked_at = now() "
            "WHERE principal_id = CAST(:u AS uuid) AND role_id = CAST(:r AS uuid)",
            u=team.admin.id,
            r=team.org.roles["admin"],
        )
        refused = _transfer(
            client, team, team.admin, role_id, team.guest, team.member, keyed(key)
        )

        assert first.status_code == 200, first.text
        assert_replayed(first, retry)
        assert_problem(refused, 403, "permission_denied")
