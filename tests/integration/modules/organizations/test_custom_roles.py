"""Custom roles: create, edit, delete, preview, and what a holder then holds.

Rules (documentation/organizations.md#custom-roles): only declared organization
permissions are ticked; a role holds the closure of its ticked names; nobody
who is no owner creates, edits or deletes a role beyond their own permissions
or edits a role they hold; names are unique regardless of case, the default
roles' names included; a role in use is not deleted; every change leaves a row
in `org_role_changes` and an audit event without free text.

The four default roles never differ the way custom roles can, so the
escalation cases use `member_holds_more`: a probe module's permission that only
the default role `member` holds, so an admin lacks it.
"""

import time
import uuid
from collections.abc import Callable, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any

import pytest
from fastapi.testclient import TestClient
from httpx2 import Response
from sqlalchemy import Engine, RowMapping, text

from tests.helpers import (
    Db,
    assert_problem,
    assert_replayed,
    insert_invitation,
    insert_org_role_assignment,
    keyed,
    new_idempotency_key,
    org_audit_events,
    pseudonym_of,
)
from tests.integration.modules.organizations.conftest import (
    PROBE_PERMISSION,
    Account,
    AccountFactory,
    GroupFunction,
    OrgFactory,
    RoleFunction,
    SettingFunction,
    Team,
)

ROLE_READ = "organizations:role.read"
ROLE_ASSIGN = "organizations:role.assign"
MEMBER_READ = "organizations:member.read"
INVITE = "organizations:member.invite"
PLATFORM = "permissions:platform_role.read"
ROLE_KEYS = {
    "id",
    "key",
    "name",
    "description",
    "builtin",
    "max_holders",
    "permissions",
    "ticked_permissions",
}
CHANGE_KEYS = {"id", "action", "changed_by", "diff", "reason", "created_at"}
# Any: response bodies are untyped JSON.
type Body = dict[str, Any]
type Give = Callable[..., str]


def _create(
    client: TestClient, team: Team, caller: Account, **body: object
) -> Response:
    return client.post(f"{team.org.url}/roles", json=body, headers=caller.headers)


def _edit(
    client: TestClient,
    team: Team,
    caller: Account,
    role_id: str,
    headers: dict[str, str] | None = None,
    /,
    **body: object,
) -> Response:
    return client.patch(
        f"{team.org.url}/roles/{role_id}",
        json=body,
        headers={**caller.headers, **(headers or {})},
    )


def _delete(client: TestClient, team: Team, caller: Account, role_id: str) -> Response:
    return client.delete(f"{team.org.url}/roles/{role_id}", headers=caller.headers)


def _preview(
    client: TestClient,
    team: Team,
    caller: Account,
    role_id: str,
    permissions: list[str],
    **params: str | int,
) -> Response:
    return client.post(
        f"{team.org.url}/roles/{role_id}/preview",
        json={"permissions": permissions},
        params=params,
        headers=caller.headers,
    )


def _permissions(client: TestClient, team: Team, who: Account) -> list[str]:
    r = client.get(f"{team.org.url}/members/me/permissions", headers=who.headers)
    assert r.status_code == 200, r.text
    return list(r.json()["permissions"])


def _changes(db: Db, role_id: str) -> Sequence[RowMapping]:
    return db.rows(
        "SELECT action, changed_by, diff, reason FROM org_role_changes "
        "WHERE role_id = CAST(:r AS uuid) ORDER BY id",
        r=role_id,
    )


def _history(
    client: TestClient, team: Team, caller: Account, role_id: str, **params: str | int
) -> Response:
    return client.get(
        f"{team.org.url}/roles/{role_id}/changes",
        params=params,
        headers=caller.headers,
    )


def _wait_until_blocked(db: Db, pending: Future[Response]) -> None:
    """Return once a backend waits for a lock, or the request has finished."""
    deadline = time.monotonic() + 30
    while not pending.done():
        if db.scalar("SELECT count(*) FROM pg_locks WHERE NOT granted"):
            return
        assert time.monotonic() < deadline, "the request neither waited nor ended"


def _ticked(db: Db, role_id: str) -> list[str]:
    rows = db.rows(
        "SELECT permission FROM org_role_permissions "
        "WHERE role_id = CAST(:r AS uuid) ORDER BY permission",
        r=role_id,
    )
    return [row["permission"] for row in rows]


class TestCreate:
    def test_an_owner_creates_a_role_that_holds_the_closure_of_its_ticks(
        self, client: TestClient, db: Db, team: Team
    ) -> None:
        r = _create(
            client,
            team,
            team.owner,
            name=" Auditor ",
            description="Reads the books",
            permissions=[ROLE_ASSIGN, MEMBER_READ, MEMBER_READ],
            max_holders=2,
            reason="Quarterly audit",
        )

        assert r.status_code == 201, r.text
        body: Body = r.json()
        assert set(body) == ROLE_KEYS
        assert (body["name"], body["key"], body["builtin"], body["max_holders"]) == (
            "Auditor",
            None,
            False,
            2,
        )
        assert body["permissions"] == sorted([ROLE_ASSIGN, ROLE_READ, MEMBER_READ])
        assert body["ticked_permissions"] == sorted([ROLE_ASSIGN, MEMBER_READ])
        assert _ticked(db, body["id"]) == sorted([ROLE_ASSIGN, MEMBER_READ])
        listed = client.get(f"{team.org.url}/roles", headers=team.member.headers)
        assert listed.json()[-1] == body

    def test_the_creation_is_kept_in_the_history_and_audited_without_free_text(
        self, client: TestClient, db: Db, team: Team
    ) -> None:
        r = _create(
            client,
            team,
            team.owner,
            name="Auditor",
            description="Secret plans",
            permissions=[MEMBER_READ],
            reason="Because of the audit",
        )
        role_id = r.json()["id"]

        [change] = _changes(db, role_id)
        assert change["action"] == "created"
        assert str(change["changed_by"]) == team.owner.id
        assert change["reason"] == "Because of the audit"
        assert change["diff"] == {
            "name": [None, "Auditor"],
            "description": [None, "Secret plans"],
            "max_holders": [None, None],
            "permissions_added": [MEMBER_READ],
            "permissions_removed": [],
        }
        [event] = org_audit_events(db, "organizations.role_created", team.org.id)
        assert str(event["actor_pseudonym"]) == pseudonym_of(db, team.owner.id)
        assert event["details"] == {
            "role_id": role_id,
            "permissions_added": MEMBER_READ,
            "max_holders": None,
        }
        assert "audit" not in str(event["details"]).lower()
        assert "secret" not in str(event["details"]).lower()

    def test_an_admin_creates_a_role_within_their_permissions(
        self, client: TestClient, team: Team
    ) -> None:
        r = _create(client, team, team.admin, name="Helper", permissions=[INVITE])

        assert r.status_code == 201, r.text

    @pytest.mark.usefixtures("member_holds_more")
    def test_an_admin_cannot_create_a_role_with_a_permission_they_lack(
        self, client: TestClient, db: Db, team: Team
    ) -> None:
        r = _create(
            client, team, team.admin, name="Prober", permissions=[PROBE_PERMISSION]
        )

        assert_problem(r, 403, "role_exceeds_own_permissions")
        assert db.scalar("SELECT count(*) FROM org_role_changes") == 0
        owner = _create(
            client, team, team.owner, name="Prober", permissions=[PROBE_PERMISSION]
        )
        assert owner.status_code == 201, owner.text

    def test_an_unknown_or_platform_permission_is_a_400_that_names_it(
        self, client: TestClient, team: Team
    ) -> None:
        r = _create(
            client,
            team,
            team.owner,
            name="Odd",
            permissions=[ROLE_READ, "nobody:thing.use", PLATFORM],
        )

        assert_problem(r, 400, "unknown_permission")
        assert r.json()["permissions"] == sorted(["nobody:thing.use", PLATFORM])

    @pytest.mark.parametrize("name", ["auditor", "AUDITOR", "Admin", "owner"])
    def test_a_taken_name_is_a_409_regardless_of_case(
        self, client: TestClient, team: Team, custom_role: RoleFunction, name: str
    ) -> None:
        custom_role("Auditor")

        r = _create(client, team, team.owner, name=name)

        assert_problem(r, 409, "role_name_taken")

    def test_the_name_of_a_deleted_role_is_free_again(
        self, client: TestClient, team: Team, custom_role: RoleFunction
    ) -> None:
        role_id = custom_role("Auditor")
        assert _delete(client, team, team.owner, role_id).status_code == 204

        assert _create(client, team, team.owner, name="auditor").status_code == 201

    def test_the_number_of_custom_roles_is_bounded(
        self,
        client: TestClient,
        team: Team,
        custom_role: RoleFunction,
        set_setting: SettingFunction,
    ) -> None:
        set_setting("organizations.custom_roles_max", 2)
        custom_role("One")
        deleted = custom_role("Gone")
        assert _delete(client, team, team.owner, deleted).status_code == 204
        custom_role("Two")

        r = _create(client, team, team.owner, name="Three")

        assert_problem(r, 409, "custom_role_limit_reached")

    @pytest.mark.parametrize(
        "body",
        [
            {"name": " "},
            {"name": "r", "max_holders": 0},
            {"name": "r", "permissions": "organizations:role.read"},
            {"name": "r", "builtin": True},
        ],
        ids=["blank-name", "zero-limit", "not-a-list", "unknown-field"],
    )
    def test_an_invalid_body_is_a_422(
        self, client: TestClient, team: Team, body: dict[str, object]
    ) -> None:
        assert_problem(
            _create(client, team, team.owner, **body), 422, "validation_error"
        )

    def test_a_retry_with_the_same_key_creates_one_role(
        self, client: TestClient, db: Db, team: Team
    ) -> None:
        key = new_idempotency_key()

        def send() -> Response:
            return client.post(
                f"{team.org.url}/roles",
                json={"name": "Once"},
                headers=keyed(key, team.owner.headers),
            )

        first, retry = send(), send()

        assert first.status_code == 201, first.text
        assert_replayed(first, retry)
        assert db.scalar("SELECT count(*) FROM org_role_changes") == 1


class TestResolution:
    def test_a_holder_holds_the_closure_and_passes_the_routes_it_opens(
        self, client: TestClient, team: Team, custom_role: RoleFunction, give: Give
    ) -> None:
        role_id = custom_role("Inviter", INVITE)
        give(role_id, team.guest.id)

        assert _permissions(client, team, team.guest) == sorted(
            [INVITE, MEMBER_READ, ROLE_READ]
        )
        r = client.get(f"{team.org.url}/invitations", headers=team.guest.headers)
        assert r.status_code == 200, r.text

    def test_a_stored_name_no_module_declares_is_ignored(
        self,
        client: TestClient,
        db: Db,
        team: Team,
        custom_role: RoleFunction,
        give: Give,
    ) -> None:
        role_id = custom_role("Mixed", MEMBER_READ)
        db.execute(
            "INSERT INTO org_role_permissions (id, org_id, role_id, permission) "
            "VALUES (gen_random_uuid(), CAST(:o AS uuid), CAST(:r AS uuid), "
            "'gone:thing.use')",
            o=team.org.id,
            r=role_id,
        )
        give(role_id, team.guest.id)

        assert _permissions(client, team, team.guest) == [MEMBER_READ]
        roles = client.get(f"{team.org.url}/roles", headers=team.owner.headers).json()
        assert roles[-1]["permissions"] == [MEMBER_READ]
        # Sent back, the unknown name would be refused; it is not offered.
        assert roles[-1]["ticked_permissions"] == [MEMBER_READ]

    def test_a_deleted_role_gives_nothing(
        self,
        client: TestClient,
        db: Db,
        team: Team,
        custom_role: RoleFunction,
        give: Give,
    ) -> None:
        role_id = custom_role("Old", MEMBER_READ)
        give(role_id, team.guest.id)
        db.execute(
            "UPDATE org_roles SET deleted_at = now() WHERE id = CAST(:r AS uuid)",
            r=role_id,
        )

        assert _permissions(client, team, team.guest) == []


class TestEdit:
    def test_an_edit_changes_what_holders_hold_and_is_kept_in_the_history(
        self,
        client: TestClient,
        db: Db,
        team: Team,
        custom_role: RoleFunction,
        give: Give,
    ) -> None:
        role_id = custom_role("Reader", MEMBER_READ)
        give(role_id, team.guest.id)

        r = _edit(
            client,
            team,
            team.admin,
            role_id,
            name="Inviter",
            description="Invites",
            permissions=[INVITE],
            reason="New duties",
        )

        assert r.status_code == 200, r.text
        assert (r.json()["name"], r.json()["description"]) == ("Inviter", "Invites")
        assert r.json()["permissions"] == sorted([INVITE, MEMBER_READ, ROLE_READ])
        assert r.json()["ticked_permissions"] == [INVITE]
        assert _ticked(db, role_id) == [INVITE]
        assert INVITE in _permissions(client, team, team.guest)
        change = _changes(db, role_id)[-1]
        assert (change["action"], change["reason"]) == ("updated", "New duties")
        assert str(change["changed_by"]) == team.admin.id
        assert change["diff"] == {
            "name": ["Reader", "Inviter"],
            "description": [None, "Invites"],
            "permissions_added": [INVITE],
            "permissions_removed": [MEMBER_READ],
        }
        [event] = org_audit_events(db, "organizations.role_updated", team.org.id)
        assert event["details"] == {
            "role_id": role_id,
            "permissions_added": INVITE,
            "permissions_removed": MEMBER_READ,
        }

    def test_a_field_left_out_stays_and_null_clears(
        self, client: TestClient, team: Team, custom_role: RoleFunction
    ) -> None:
        role_id = custom_role("Capped", MEMBER_READ, max_holders=3)

        r = _edit(client, team, team.owner, role_id, max_holders=None)

        assert r.status_code == 200, r.text
        assert (r.json()["max_holders"], r.json()["permissions"]) == (
            None,
            [MEMBER_READ],
        )

    def test_an_edit_without_a_change_writes_nothing(
        self, client: TestClient, db: Db, team: Team, custom_role: RoleFunction
    ) -> None:
        role_id = custom_role("Same", MEMBER_READ)

        r = _edit(
            client, team, team.owner, role_id, name="Same", permissions=[MEMBER_READ]
        )

        assert r.status_code == 200, r.text
        assert len(_changes(db, role_id)) == 1
        assert org_audit_events(db, "organizations.role_updated", team.org.id) == []

    @pytest.mark.parametrize("key", ["owner", "admin", "member", "guest"])
    def test_a_default_role_is_never_edited(
        self, client: TestClient, team: Team, key: str
    ) -> None:
        r = _edit(client, team, team.owner, team.org.roles[key], name="Boss")

        assert_problem(r, 403, "builtin_role_immutable")

    def test_an_unknown_or_deleted_role_is_a_404(
        self, client: TestClient, team: Team, custom_role: RoleFunction
    ) -> None:
        role_id = custom_role("Gone")
        assert _delete(client, team, team.owner, role_id).status_code == 204

        assert_problem(
            _edit(client, team, team.owner, role_id, name="Back"), 404, "role_not_found"
        )

    def test_a_taken_name_is_a_409(
        self, client: TestClient, team: Team, custom_role: RoleFunction
    ) -> None:
        custom_role("One")
        role_id = custom_role("Two")

        assert_problem(
            _edit(client, team, team.owner, role_id, name="ONE"),
            409,
            "role_name_taken",
        )

    @pytest.mark.parametrize("field", ["name", "permissions"])
    def test_null_for_the_name_or_the_list_is_a_422(
        self, client: TestClient, team: Team, custom_role: RoleFunction, field: str
    ) -> None:
        role_id = custom_role("Role")

        assert_problem(
            _edit(client, team, team.owner, role_id, **{field: None}),
            422,
            "validation_error",
        )

    def test_a_non_owner_may_not_edit_a_role_they_hold(
        self, client: TestClient, team: Team, custom_role: RoleFunction, give: Give
    ) -> None:
        role_id = custom_role("Mine", MEMBER_READ)
        give(role_id, team.admin.id)

        r = _edit(client, team, team.admin, role_id, name="Still mine")

        assert_problem(r, 403, "own_role_edit")

    def test_a_non_owner_may_not_edit_a_role_they_hold_through_a_group(
        self,
        client: TestClient,
        team: Team,
        custom_role: RoleFunction,
        group: GroupFunction,
        give: Give,
    ) -> None:
        role_id = custom_role("Ours", MEMBER_READ)
        give(role_id, group("Staff", team.admin), group=True)

        r = _edit(client, team, team.admin, role_id, permissions=[])

        assert_problem(r, 403, "own_role_edit")

    def test_an_owner_edits_a_role_they_hold(
        self, client: TestClient, team: Team, custom_role: RoleFunction, give: Give
    ) -> None:
        role_id = custom_role("Mine", MEMBER_READ)
        give(role_id, team.owner.id)

        assert _edit(client, team, team.owner, role_id, name="Ok").status_code == 200

    @pytest.mark.usefixtures("member_holds_more")
    def test_a_non_owner_may_neither_raise_a_role_above_nor_edit_one_above_them(
        self, client: TestClient, team: Team, custom_role: RoleFunction
    ) -> None:
        plain = custom_role("Plain", MEMBER_READ)
        probing = custom_role("Probing", PROBE_PERMISSION)

        raise_it = _edit(
            client, team, team.admin, plain, permissions=[PROBE_PERMISSION]
        )
        rename_it = _edit(client, team, team.admin, probing, name="Renamed")
        lower_it = _edit(client, team, team.admin, probing, permissions=[])

        for r in (raise_it, rename_it, lower_it):
            assert_problem(r, 403, "role_exceeds_own_permissions")
        assert (
            _edit(client, team, team.owner, plain, permissions=[PROBE_PERMISSION])
        ).status_code == 200

    def test_a_limit_below_the_active_and_scheduled_holders_is_a_409(
        self,
        client: TestClient,
        db: Db,
        team: Team,
        custom_role: RoleFunction,
        give: Give,
    ) -> None:
        role_id = custom_role("Busy")
        give(role_id, team.member.id)
        insert_org_role_assignment(
            db, team.org.id, role_id, team.guest.id, starts="1 day"
        )

        assert_problem(
            _edit(client, team, team.owner, role_id, max_holders=1),
            409,
            "holders_exceed_limit",
        )
        assert _edit(client, team, team.owner, role_id, max_holders=2).status_code == (
            200
        )

    def test_a_limit_on_a_role_a_group_holds_is_a_409(
        self,
        client: TestClient,
        team: Team,
        custom_role: RoleFunction,
        group: GroupFunction,
        give: Give,
    ) -> None:
        role_id = custom_role("Shared")
        give(role_id, group("Crew", team.member), group=True)

        assert_problem(
            _edit(client, team, team.owner, role_id, max_holders=5),
            409,
            "role_assigned_to_group",
        )


class TestDelete:
    def test_an_unused_role_is_soft_deleted_and_audited(
        self, client: TestClient, db: Db, team: Team, custom_role: RoleFunction
    ) -> None:
        role_id = custom_role("Spare", MEMBER_READ)

        r = _delete(client, team, team.admin, role_id)

        assert r.status_code == 204, r.text
        assert db.scalar(
            "SELECT deleted_at IS NOT NULL FROM org_roles WHERE id = CAST(:r AS uuid)",
            r=role_id,
        )
        listed = client.get(f"{team.org.url}/roles", headers=team.owner.headers)
        assert role_id not in {role["id"] for role in listed.json()}
        assert _changes(db, role_id)[-1]["action"] == "deleted"
        [event] = org_audit_events(db, "organizations.role_deleted", team.org.id)
        assert event["details"] == {"role_id": role_id}

    @pytest.mark.parametrize(
        "assignment",
        [("-1 hour", None, False), ("1 day", None, False)],
        ids=["active", "scheduled"],
    )
    def test_a_role_with_an_open_assignment_is_in_use(
        self,
        client: TestClient,
        db: Db,
        team: Team,
        custom_role: RoleFunction,
        assignment: tuple[str, str | None, bool],
    ) -> None:
        starts, ends, revoked = assignment
        role_id = custom_role("Held")
        insert_org_role_assignment(
            db,
            team.org.id,
            role_id,
            team.member.id,
            starts=starts,
            ends=ends,
            revoked=revoked,
        )

        assert_problem(_delete(client, team, team.owner, role_id), 409, "role_in_use")

    def test_a_role_held_only_in_the_past_can_go(
        self, client: TestClient, db: Db, team: Team, custom_role: RoleFunction
    ) -> None:
        role_id = custom_role("Was held")
        insert_org_role_assignment(
            db, team.org.id, role_id, team.member.id, starts="-2 hours", ends="-1 hour"
        )
        insert_org_role_assignment(
            db, team.org.id, role_id, team.guest.id, revoked=True
        )

        assert _delete(client, team, team.owner, role_id).status_code == 204

    def test_a_role_an_open_invitation_offers_is_in_use(
        self, client: TestClient, db: Db, team: Team, custom_role: RoleFunction
    ) -> None:
        role_id = custom_role("Offered")
        insert_invitation(db, team.org.id, "new@example.com", role_id, team.owner.id)

        assert_problem(_delete(client, team, team.owner, role_id), 409, "role_in_use")

    @pytest.mark.parametrize("key", ["owner", "guest"])
    def test_a_default_role_is_never_deleted(
        self, client: TestClient, team: Team, key: str
    ) -> None:
        assert_problem(
            _delete(client, team, team.owner, team.org.roles[key]),
            403,
            "builtin_role_immutable",
        )

    @pytest.mark.usefixtures("member_holds_more")
    def test_a_non_owner_deletes_no_role_above_them(
        self, client: TestClient, team: Team, custom_role: RoleFunction
    ) -> None:
        role_id = custom_role("Probing", PROBE_PERMISSION)

        assert_problem(
            _delete(client, team, team.admin, role_id),
            403,
            "role_exceeds_own_permissions",
        )

    def test_an_invitation_racing_the_delete_of_its_role_is_refused(
        self,
        client: TestClient,
        db: Db,
        sync_engine: Engine,
        team: Team,
        custom_role: RoleFunction,
    ) -> None:
        """The invitation waits for the delete, then finds the role gone.

        Without the share lock it would not wait and would offer a deleted
        role; the other order is `test_a_role_an_open_invitation_offers_is_in_use`.
        """
        role_id = custom_role("Doomed")
        with sync_engine.connect() as conn, ThreadPoolExecutor(max_workers=1) as pool:
            conn.execute(
                text(
                    "UPDATE org_roles SET deleted_at = now() "
                    "WHERE id = CAST(:r AS uuid)"
                ),
                {"r": role_id},
            )
            pending = pool.submit(
                client.post,
                f"{team.org.url}/invitations",
                json={"email": "late@example.com", "role_id": role_id},
                headers=team.admin.headers,
            )
            _wait_until_blocked(db, pending)
            conn.commit()
            r = pending.result(timeout=60)

        assert_problem(r, 404, "role_not_found")
        assert (
            db.scalar(
                "SELECT count(*) FROM invitations WHERE role_id = CAST(:r AS uuid)",
                r=role_id,
            )
            == 0
        )


class TestHistory:
    def test_each_change_is_listed_newest_first(
        self, client: TestClient, team: Team
    ) -> None:
        role_id = _create(
            client,
            team,
            team.owner,
            name="Reader",
            permissions=[MEMBER_READ],
            reason="Start",
        ).json()["id"]
        edited = _edit(client, team, team.admin, role_id, permissions=[INVITE])
        assert edited.status_code == 200, edited.text

        r = _history(client, team, team.member, role_id)

        assert r.status_code == 200, r.text
        items: list[Body] = r.json()["items"]
        assert [set(item) for item in items] == [CHANGE_KEYS, CHANGE_KEYS]
        assert [item["action"] for item in items] == ["updated", "created"]
        assert [item["changed_by"] for item in items] == [team.admin.id, team.owner.id]
        assert [item["reason"] for item in items] == [None, "Start"]
        assert items[0]["diff"] == {
            "permissions_added": [INVITE],
            "permissions_removed": [MEMBER_READ],
        }

    def test_the_history_is_paged(self, client: TestClient, team: Team) -> None:
        created = _create(client, team, team.owner, name="A", permissions=[])
        role_id = created.json()["id"]
        for name in ("B", "C"):
            assert (
                _edit(client, team, team.owner, role_id, name=name).status_code == 200
            )

        first = _history(client, team, team.owner, role_id, limit=2).json()
        rest = _history(
            client, team, team.owner, role_id, cursor=first["next_cursor"]
        ).json()

        assert [item["diff"]["name"][1] for item in first["items"]] == ["C", "B"]
        assert [item["action"] for item in rest["items"]] == ["created"]
        assert rest["next_cursor"] is None

    def test_a_deleted_role_keeps_its_history(
        self, client: TestClient, team: Team, custom_role: RoleFunction
    ) -> None:
        role_id = custom_role("Spare", MEMBER_READ)
        assert _delete(client, team, team.owner, role_id).status_code == 204

        r = _history(client, team, team.owner, role_id)

        assert [item["action"] for item in r.json()["items"]] == ["deleted", "created"]

    def test_a_default_role_has_an_empty_history(
        self, client: TestClient, team: Team
    ) -> None:
        r = _history(client, team, team.owner, team.org.roles["admin"])

        assert r.status_code == 200, r.text
        assert r.json() == {"items": [], "next_cursor": None}

    def test_an_unknown_role_or_one_of_another_organization_is_a_404(
        self,
        client: TestClient,
        team: Team,
        account: AccountFactory,
        found_org: OrgFactory,
    ) -> None:
        zed = account("zed")
        foreign = found_org(zed, "Zeds")
        foreign_role = client.post(
            f"{foreign.url}/roles",
            json={"name": "Theirs", "permissions": []},
            headers=zed.headers,
        ).json()["id"]

        for role_id in (str(uuid.uuid4()), foreign_role):
            assert_problem(
                _history(client, team, team.owner, role_id), 404, "role_not_found"
            )

    def test_a_guest_gets_a_403(
        self, client: TestClient, team: Team, custom_role: RoleFunction
    ) -> None:
        role_id = custom_role("Hidden")

        assert_problem(
            _history(client, team, team.guest, role_id), 403, "permission_denied"
        )


class TestPreview:
    def test_each_holder_sees_what_they_would_gain_and_lose(
        self,
        client: TestClient,
        db: Db,
        team: Team,
        custom_role: RoleFunction,
        group: GroupFunction,
        give: Give,
    ) -> None:
        role_id = custom_role("Reader", MEMBER_READ)
        give(role_id, team.guest.id)
        give(role_id, group("Crew", team.member), group=True)

        r = _preview(client, team, team.admin, role_id, [INVITE])

        assert r.status_code == 200, r.text
        items = {item["username"]: item for item in r.json()["items"]}
        assert set(items) == {"gus", "mia"}
        # `member.invite` implies `member.read`, which Gus keeps, and `role.read`.
        assert (items["gus"]["gained"], items["gus"]["lost"]) == (
            sorted([INVITE, ROLE_READ]),
            [],
        )
        # Mia's member role holds member.read and role.read already.
        assert (items["mia"]["gained"], items["mia"]["lost"]) == ([INVITE], [])
        assert r.json()["next_cursor"] is None
        assert _ticked(db, role_id) == [MEMBER_READ]
        assert len(_changes(db, role_id)) == 1

    def test_a_holder_loses_what_no_other_role_gives(
        self, client: TestClient, team: Team, custom_role: RoleFunction, give: Give
    ) -> None:
        role_id = custom_role("Inviter", INVITE)
        give(role_id, team.guest.id)

        r = _preview(client, team, team.owner, role_id, [])

        [item] = r.json()["items"]
        assert (item["gained"], item["lost"]) == (
            [],
            sorted([INVITE, MEMBER_READ, ROLE_READ]),
        )

    def test_the_holders_are_paged(
        self, client: TestClient, team: Team, custom_role: RoleFunction, give: Give
    ) -> None:
        role_id = custom_role("Many")
        give(role_id, team.guest.id)
        give(role_id, team.member.id)

        first = _preview(client, team, team.owner, role_id, [], limit=1).json()
        second = _preview(
            client, team, team.owner, role_id, [], limit=1, cursor=first["next_cursor"]
        ).json()

        assert len(first["items"]) == len(second["items"]) == 1
        assert first["items"][0]["user_id"] != second["items"][0]["user_id"]
        assert second["next_cursor"] is None

    def test_a_default_role_is_a_403_and_an_unknown_name_a_400(
        self, client: TestClient, team: Team, custom_role: RoleFunction
    ) -> None:
        role_id = custom_role("Any")

        assert_problem(
            _preview(client, team, team.owner, team.org.roles["member"], []),
            403,
            "builtin_role_immutable",
        )
        assert_problem(
            _preview(client, team, team.owner, role_id, ["nobody:thing.use"]),
            400,
            "unknown_permission",
        )

    def test_the_list_is_required(
        self, client: TestClient, team: Team, custom_role: RoleFunction
    ) -> None:
        role_id = custom_role("Any")

        r = client.post(
            f"{team.org.url}/roles/{role_id}/preview",
            json={},
            headers=team.owner.headers,
        )

        assert_problem(r, 422, "validation_error")
