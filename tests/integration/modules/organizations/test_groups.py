"""Groups: the groups themselves, their members, roles assigned to them.

Rules (documentation/organizations.md#groups): a group member is an active
member of the organization; nobody adds or removes themselves; a caller who is
no owner changes only groups whose roles hold nothing they lack; the owner role
and roles with a holder limit never go to a group; assigning a role to one's
own group counts as changing one's own roles. A member holds the roles of the
groups they are active in. Deleting a group, and the end of a membership, end
the group rows; the rows stay as history.
"""

from collections.abc import Callable, Sequence
from datetime import timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from httpx2 import Response
from sqlalchemy import RowMapping

from tests.helpers import (
    Db,
    assert_problem,
    backdate_starts,
    db_clock,
    insert_group_member,
    insert_org_role_assignment,
    org_audit_events,
)
from tests.integration.modules.organizations.conftest import (
    PROBE_PERMISSION,
    Account,
    GroupFunction,
    RoleFunction,
    SettingFunction,
    Team,
)

MEMBER_READ = "organizations:member.read"
ROLE_READ = "organizations:role.read"
INVITE = "organizations:member.invite"
GROUP_KEYS = {"id", "name", "description", "created_at", "updated_at"}
GROUP_MEMBER_KEYS = {
    "id",
    "group_id",
    "user_id",
    "status",
    "starts_at",
    "ends_at",
    "added_by",
    "created_at",
    "removed_at",
    "removed_by",
    "remove_reason",
}
# Any: response bodies are untyped JSON.
type Body = dict[str, Any]
type Give = Callable[..., str]


def _groups(team: Team) -> str:
    return f"{team.org.url}/groups"


def _add(
    client: TestClient,
    team: Team,
    caller: Account,
    group_id: str,
    user: Account,
    **extra: object,
) -> Response:
    return client.post(
        f"{_groups(team)}/{group_id}/members",
        json={"user_id": user.id, **extra},
        headers=caller.headers,
    )


def _remove(
    client: TestClient, team: Team, caller: Account, group_id: str, user: Account
) -> Response:
    return client.delete(
        f"{_groups(team)}/{group_id}/members/{user.id}", headers=caller.headers
    )


def _assign_to_group(
    client: TestClient, team: Team, caller: Account, group_id: str, role_id: str
) -> Response:
    return client.post(
        f"{team.org.url}/role-assignments",
        json={"group_id": group_id, "role_id": role_id},
        headers=caller.headers,
    )


def _mine(client: TestClient, team: Team, who: Account) -> Body:
    r = client.get(f"{team.org.url}/members/me/permissions", headers=who.headers)
    assert r.status_code == 200, r.text
    body: Body = r.json()
    return body


def _member_rows(db: Db, group_id: str) -> Sequence[RowMapping]:
    return db.rows(
        "SELECT user_id, removed_at, removed_by, remove_reason, upper(valid) AS ends "
        "FROM org_group_members WHERE group_id = CAST(:g AS uuid) ORDER BY id",
        g=group_id,
    )


class TestGroups:
    def test_an_admin_creates_a_group_and_members_list_it(
        self, client: TestClient, db: Db, team: Team
    ) -> None:
        r = client.post(
            _groups(team),
            json={"name": " Crew ", "description": "The crew"},
            headers=team.admin.headers,
        )

        assert r.status_code == 201, r.text
        assert set(r.json()) == GROUP_KEYS
        assert (r.json()["name"], r.json()["description"]) == ("Crew", "The crew")
        listed = client.get(_groups(team), headers=team.member.headers)
        assert [g["id"] for g in listed.json()["items"]] == [r.json()["id"]]
        [event] = org_audit_events(db, "organizations.group_created", team.org.id)
        assert event["details"] == {"group_id": r.json()["id"]}

    def test_a_taken_name_is_a_409_regardless_of_case(
        self, client: TestClient, team: Team, group: GroupFunction
    ) -> None:
        group("Crew")

        r = client.post(
            _groups(team), json={"name": "CREW"}, headers=team.owner.headers
        )

        assert_problem(r, 409, "group_name_taken")

    def test_the_number_of_groups_is_bounded(
        self,
        client: TestClient,
        team: Team,
        group: GroupFunction,
        set_setting: SettingFunction,
    ) -> None:
        set_setting("organizations.groups_max", 1)
        group("One")

        r = client.post(_groups(team), json={"name": "Two"}, headers=team.owner.headers)

        assert_problem(r, 409, "group_limit_reached")

    @pytest.mark.parametrize(
        "body", [{"name": ""}, {"name": "x" * 101}, {"name": "ok", "org_id": "x"}]
    )
    def test_an_invalid_body_is_a_422(
        self, client: TestClient, team: Team, body: dict[str, object]
    ) -> None:
        r = client.post(_groups(team), json=body, headers=team.owner.headers)

        assert_problem(r, 422, "validation_error")

    def test_a_group_is_renamed_and_its_description_cleared(
        self, client: TestClient, db: Db, team: Team, group: GroupFunction
    ) -> None:
        group_id = group("Crew")

        r = client.patch(
            f"{_groups(team)}/{group_id}",
            json={"name": "Deck", "description": None},
            headers=team.admin.headers,
        )

        assert r.status_code == 200, r.text
        assert (r.json()["name"], r.json()["description"]) == ("Deck", None)
        assert (
            len(org_audit_events(db, "organizations.group_updated", team.org.id)) == 1
        )

    def test_a_rename_to_a_taken_name_is_a_409_and_an_unknown_group_a_404(
        self, client: TestClient, team: Team, group: GroupFunction
    ) -> None:
        group("Crew")
        deck = group("Deck")

        taken = client.patch(
            f"{_groups(team)}/{deck}", json={"name": "crew"}, headers=team.owner.headers
        )
        unknown = client.patch(
            f"{_groups(team)}/{team.outsider.id}",
            json={"name": "x"},
            headers=team.owner.headers,
        )

        assert_problem(taken, 409, "group_name_taken")
        assert_problem(unknown, 404, "group_not_found")


class TestGroupMembers:
    def test_an_admin_adds_a_member_who_then_holds_the_groups_roles(
        self,
        client: TestClient,
        db: Db,
        team: Team,
        group: GroupFunction,
        custom_role: RoleFunction,
        give: Give,
    ) -> None:
        group_id = group("Crew")
        give(custom_role("Inviter", INVITE), group_id, group=True)

        r = _add(client, team, team.admin, group_id, team.guest)

        assert r.status_code == 201, r.text
        assert set(r.json()) == GROUP_MEMBER_KEYS
        assert (r.json()["user_id"], r.json()["status"], r.json()["added_by"]) == (
            team.guest.id,
            "active",
            team.admin.id,
        )
        backdate_starts(db, team.org.id)
        mine = _mine(client, team, team.guest)
        assert INVITE in mine["permissions"]
        assert mine["groups"] == [group_id]
        [event] = org_audit_events(db, "organizations.group_member_added", team.org.id)
        assert event["details"]["group_id"] == group_id

    def test_the_members_are_listed_and_the_history_on_request(
        self, client: TestClient, db: Db, team: Team, group: GroupFunction
    ) -> None:
        group_id = group("Crew", team.member)
        insert_group_member(db, team.org.id, group_id, team.guest.id, removed=True)

        open_rows = client.get(
            f"{_groups(team)}/{group_id}/members", headers=team.member.headers
        ).json()
        history = client.get(
            f"{_groups(team)}/{group_id}/members",
            params={"include_closed": True},
            headers=team.member.headers,
        ).json()

        assert [row["user_id"] for row in open_rows["items"]] == [team.member.id]
        assert {row["status"] for row in history["items"]} == {"active", "revoked"}

    def test_a_scheduled_membership_gives_nothing_yet(
        self,
        client: TestClient,
        db: Db,
        team: Team,
        group: GroupFunction,
        custom_role: RoleFunction,
        give: Give,
    ) -> None:
        group_id = group("Crew")
        give(custom_role("Inviter", INVITE), group_id, group=True)
        start = db_clock(db) + timedelta(days=1)

        r = _add(
            client, team, team.owner, group_id, team.guest, starts_at=start.isoformat()
        )

        assert r.json()["status"] == "scheduled"
        assert _mine(client, team, team.guest) == {
            "roles": [team.org.roles["guest"]],
            "groups": [],
            "permissions": [],
        }

    def test_nobody_adds_or_removes_themselves(
        self, client: TestClient, team: Team, group: GroupFunction
    ) -> None:
        group_id = group("Crew", team.owner)

        assert_problem(
            _add(client, team, team.admin, group_id, team.admin),
            403,
            "own_group_membership",
        )
        assert_problem(
            _remove(client, team, team.owner, group_id, team.owner),
            403,
            "own_group_membership",
        )

    def test_only_active_members_of_the_organization_join_a_group(
        self, client: TestClient, team: Team, group: GroupFunction
    ) -> None:
        group_id = group("Crew")

        r = _add(client, team, team.owner, group_id, team.outsider)

        assert_problem(r, 409, "not_a_member")

    def test_an_overlapping_membership_is_a_409_and_a_bad_range_a_400(
        self, client: TestClient, db: Db, team: Team, group: GroupFunction
    ) -> None:
        group_id = group("Crew", team.member)
        now = db_clock(db)

        overlap = _add(client, team, team.owner, group_id, team.member)
        bad = _add(
            client,
            team,
            team.owner,
            group_id,
            team.guest,
            starts_at=(now + timedelta(days=2)).isoformat(),
            ends_at=(now + timedelta(days=1)).isoformat(),
        )

        assert_problem(overlap, 409, "group_member_overlap")
        assert_problem(bad, 400, "invalid_validity_range")

    def test_an_unknown_or_deleted_group_is_a_404(
        self, client: TestClient, db: Db, team: Team, group: GroupFunction
    ) -> None:
        group_id = group("Crew")
        db.execute(
            "UPDATE org_groups SET deleted_at = now() WHERE id = CAST(:g AS uuid)",
            g=group_id,
        )

        assert_problem(
            _add(client, team, team.owner, group_id, team.member),
            404,
            "group_not_found",
        )
        assert_problem(
            client.get(
                f"{_groups(team)}/{group_id}/members", headers=team.owner.headers
            ),
            404,
            "group_not_found",
        )

    @pytest.mark.usefixtures("member_holds_more")
    def test_a_non_owner_changes_no_group_whose_roles_hold_more(
        self,
        client: TestClient,
        team: Team,
        group: GroupFunction,
        custom_role: RoleFunction,
        give: Give,
    ) -> None:
        group_id = group("Probers", team.member)
        give(custom_role("Probing", PROBE_PERMISSION), group_id, group=True)

        add = _add(client, team, team.admin, group_id, team.guest)
        remove = _remove(client, team, team.admin, group_id, team.member)
        delete = client.delete(
            f"{_groups(team)}/{group_id}", headers=team.admin.headers
        )

        for r in (add, remove, delete):
            assert_problem(r, 403, "group_exceeds_own_permissions")
        assert _add(client, team, team.owner, group_id, team.guest).status_code == 201

    def test_a_removed_member_loses_the_groups_roles_and_the_row_stays(
        self,
        client: TestClient,
        db: Db,
        team: Team,
        group: GroupFunction,
        custom_role: RoleFunction,
        give: Give,
    ) -> None:
        group_id = group("Crew", team.guest)
        give(custom_role("Inviter", INVITE), group_id, group=True)
        assert INVITE in _mine(client, team, team.guest)["permissions"]

        r = _remove(client, team, team.admin, group_id, team.guest)

        assert r.status_code == 204, r.text
        assert _mine(client, team, team.guest)["permissions"] == []
        [row] = _member_rows(db, group_id)
        assert str(row["removed_by"]) == team.admin.id
        assert row["remove_reason"] is None
        [event] = org_audit_events(
            db, "organizations.group_member_removed", team.org.id
        )
        assert event["details"]["group_id"] == group_id

    def test_removing_someone_who_is_not_in_the_group_is_a_404(
        self, client: TestClient, team: Team, group: GroupFunction
    ) -> None:
        group_id = group("Crew")

        assert_problem(
            _remove(client, team, team.owner, group_id, team.member),
            404,
            "group_member_not_found",
        )


class TestRolesOfGroups:
    def test_a_role_assigned_to_a_group_reaches_its_members(
        self,
        client: TestClient,
        db: Db,
        team: Team,
        group: GroupFunction,
        custom_role: RoleFunction,
    ) -> None:
        group_id = group("Crew", team.guest)
        role_id = custom_role("Inviter", INVITE)

        r = _assign_to_group(client, team, team.admin, group_id, role_id)

        assert r.status_code == 201, r.text
        body: Body = r.json()
        assert (body["principal_type"], body["user_id"], body["group_id"]) == (
            "group",
            None,
            group_id,
        )
        backdate_starts(db, team.org.id)
        mine = _mine(client, team, team.guest)
        assert (mine["roles"], mine["groups"]) == (
            sorted([role_id, team.org.roles["guest"]]),
            [group_id],
        )
        assert INVITE in mine["permissions"]
        listed = client.get(f"{team.org.url}/members", headers=team.owner.headers)
        gus = next(m for m in listed.json()["items"] if m["username"] == "gus")
        assert (gus["roles"], gus["groups"]) == (
            sorted([role_id, team.org.roles["guest"]]),
            [group_id],
        )
        [event] = org_audit_events(db, "organizations.role_assigned", team.org.id)[-1:]
        assert event["details"]["group_id"] == group_id
        assert event["target_ref"] is None

    def test_the_assignments_of_a_group_are_listed_by_group(
        self,
        client: TestClient,
        team: Team,
        group: GroupFunction,
        custom_role: RoleFunction,
        give: Give,
    ) -> None:
        group_id = group("Crew")
        assignment = give(custom_role("Inviter", INVITE), group_id, group=True)

        r = client.get(
            f"{team.org.url}/role-assignments",
            params={"group_id": group_id},
            headers=team.member.headers,
        )

        assert [item["id"] for item in r.json()["items"]] == [assignment]

    def test_the_owner_role_never_goes_to_a_group(
        self, client: TestClient, team: Team, group: GroupFunction
    ) -> None:
        group_id = group("Crew")

        r = _assign_to_group(
            client, team, team.owner, group_id, team.org.roles["owner"]
        )

        assert_problem(r, 400, "owner_not_assignable_to_group")

    def test_a_role_with_a_holder_limit_never_goes_to_a_group(
        self,
        client: TestClient,
        team: Team,
        group: GroupFunction,
        custom_role: RoleFunction,
    ) -> None:
        group_id = group("Crew")
        role_id = custom_role("Treasurer", max_holders=1)

        r = _assign_to_group(client, team, team.owner, group_id, role_id)

        assert_problem(r, 409, "role_has_holder_limit")

    def test_assigning_or_revoking_a_role_of_ones_own_group_is_ones_own_change(
        self,
        client: TestClient,
        team: Team,
        group: GroupFunction,
        custom_role: RoleFunction,
        give: Give,
    ) -> None:
        group_id = group("Staff", team.admin)
        role_id = custom_role("Inviter", INVITE)
        assignment = give(custom_role("Reader", MEMBER_READ), group_id, group=True)

        assign = _assign_to_group(client, team, team.admin, group_id, role_id)
        revoke = client.post(
            f"{team.org.url}/role-assignments/{assignment}/revoke",
            json={},
            headers=team.admin.headers,
        )

        assert_problem(assign, 403, "own_role_assignment")
        assert_problem(revoke, 403, "own_role_assignment")

    def test_an_unknown_group_is_a_404_and_both_principals_a_422(
        self, client: TestClient, team: Team, custom_role: RoleFunction
    ) -> None:
        role_id = custom_role("Inviter", INVITE)

        unknown = _assign_to_group(client, team, team.owner, team.outsider.id, role_id)
        both = client.post(
            f"{team.org.url}/role-assignments",
            json={
                "user_id": team.member.id,
                "group_id": team.member.id,
                "role_id": role_id,
            },
            headers=team.owner.headers,
        )

        assert_problem(unknown, 404, "group_not_found")
        assert_problem(both, 422, "validation_error")

    def test_revoking_a_groups_role_takes_it_from_every_member(
        self,
        client: TestClient,
        team: Team,
        group: GroupFunction,
        custom_role: RoleFunction,
        give: Give,
    ) -> None:
        group_id = group("Crew", team.guest)
        assignment = give(custom_role("Inviter", INVITE), group_id, group=True)

        r = client.post(
            f"{team.org.url}/role-assignments/{assignment}/revoke",
            json={},
            headers=team.admin.headers,
        )

        assert r.status_code == 200, r.text
        assert r.json()["group_id"] == group_id
        assert _mine(client, team, team.guest)["permissions"] == []

    @pytest.mark.parametrize(
        "shape",
        [
            ("-1 hour", None, True),
            ("-2 hours", "-1 hour", False),
            ("1 hour", None, False),
        ],
        ids=["removed", "ended", "scheduled"],
    )
    def test_a_group_membership_that_does_not_count_now_gives_nothing(
        self,
        client: TestClient,
        db: Db,
        team: Team,
        group: GroupFunction,
        custom_role: RoleFunction,
        give: Give,
        shape: tuple[str, str | None, bool],
    ) -> None:
        starts, ends, removed = shape
        group_id = group("Crew")
        give(custom_role("Inviter", INVITE), group_id, group=True)
        insert_group_member(
            db,
            team.org.id,
            group_id,
            team.guest.id,
            starts=starts,
            ends=ends,
            removed=removed,
        )

        assert _mine(client, team, team.guest)["permissions"] == []

    def test_a_scheduled_role_of_a_group_gives_nothing_yet(
        self,
        client: TestClient,
        db: Db,
        team: Team,
        group: GroupFunction,
        custom_role: RoleFunction,
    ) -> None:
        group_id = group("Crew", team.guest)
        insert_org_role_assignment(
            db,
            team.org.id,
            custom_role("Inviter", INVITE),
            group_id,
            starts="1 hour",
            principal_type="group",
        )

        assert _mine(client, team, team.guest)["permissions"] == []


class TestEndings:
    def test_deleting_a_group_ends_its_members_and_revokes_its_roles_at_once(
        self,
        client: TestClient,
        db: Db,
        team: Team,
        group: GroupFunction,
        custom_role: RoleFunction,
        give: Give,
    ) -> None:
        group_id = group("Crew", team.guest, team.member)
        assignment = give(custom_role("Inviter", INVITE), group_id, group=True)

        r = client.delete(f"{_groups(team)}/{group_id}", headers=team.admin.headers)

        assert r.status_code == 204, r.text
        assert {row["remove_reason"] for row in _member_rows(db, group_id)} == {
            "group_deleted"
        }
        assert db.one(
            "SELECT revoke_reason, revoked_by FROM org_role_assignments "
            "WHERE id = CAST(:a AS uuid)",
            a=assignment,
        ) == {
            "revoke_reason": "group_deleted",
            "revoked_by": db.scalar("SELECT CAST(:u AS uuid)", u=team.admin.id),
        }
        assert _mine(client, team, team.guest)["permissions"] == []
        assert (
            client.get(_groups(team), headers=team.owner.headers).json()["items"] == []
        )
        [event] = org_audit_events(db, "organizations.group_deleted", team.org.id)
        assert event["details"] == {
            "group_id": group_id,
            "members_removed": 2,
            "assignments_revoked": 1,
        }
        assert (
            db.scalar(
                "SELECT count(*) FROM org_groups WHERE id = CAST(:g AS uuid)",
                g=group_id,
            )
            == 1
        )

    def test_the_end_of_a_membership_ends_the_users_groups(
        self, client: TestClient, db: Db, team: Team, group: GroupFunction
    ) -> None:
        crew = group("Crew", team.guest)
        deck = group("Deck", team.guest)

        r = client.delete(
            f"{team.org.url}/members/{team.guest.id}", headers=team.admin.headers
        )

        assert r.status_code == 204, r.text
        for group_id in (crew, deck):
            [row] = _member_rows(db, group_id)
            assert row["remove_reason"] == "membership_ended"
            assert str(row["removed_by"]) == team.admin.id

    def test_leaving_ends_the_callers_groups(
        self, client: TestClient, db: Db, team: Team, group: GroupFunction
    ) -> None:
        crew = group("Crew", team.member)

        r = client.post(f"{team.org.url}/members/me/leave", headers=team.member.headers)

        assert r.status_code == 204, r.text
        [row] = _member_rows(db, crew)
        assert row["remove_reason"] == "membership_ended"

    @pytest.mark.usefixtures("member_holds_more")
    def test_removing_a_member_counts_what_their_groups_give(
        self,
        client: TestClient,
        team: Team,
        group: GroupFunction,
        custom_role: RoleFunction,
        give: Give,
    ) -> None:
        """Gus is a guest, but a group gives him what the admin lacks."""
        group_id = group("Probers", team.guest)
        give(custom_role("Probing", PROBE_PERMISSION), group_id, group=True)

        r = client.delete(
            f"{team.org.url}/members/{team.guest.id}", headers=team.admin.headers
        )

        assert_problem(r, 403, "member_exceeds_own_permissions")
