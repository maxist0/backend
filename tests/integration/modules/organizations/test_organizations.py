"""Founding, listing, reading and renaming organizations.

Access (tokens, memberships, the permission matrix) is in `test_access.py`.
"""

import uuid
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from tests.helpers import (
    ORGS,
    Db,
    assert_problem,
    assert_rate_limited,
    assert_replayed,
    audit_events_mentioning,
    bearer,
    idempotency_rows,
    insert_membership,
    insert_organization,
    keyed,
    new_idempotency_key,
    org_audit_events,
    pseudonym_of,
)
from tests.integration.modules.organizations.conftest import (
    AccountFactory,
    JoinFunction,
    OrgFactory,
    Team,
)


class TestCreate:
    def test_the_founder_gets_201_and_becomes_member_and_owner(
        self, client: TestClient, db: Db, account: AccountFactory
    ) -> None:
        olga = account("olga")

        r = client.post(ORGS, json={"name": "Acme"}, headers=olga.headers)

        assert r.status_code == 201, r.text
        assert r.headers["content-type"] == "application/json"
        assert r.headers["X-Request-ID"]
        body = r.json()
        assert set(body) == {"id", "name", "created_at", "updated_at"}
        assert body["name"] == "Acme"
        org = db.one(
            "SELECT name, created_by FROM organizations WHERE id = CAST(:i AS uuid)",
            i=body["id"],
        )
        assert (org["name"], str(org["created_by"])) == ("Acme", olga.id)
        member = db.one(
            "SELECT user_id, upper_inf(valid) AS open_ended, ended_at "
            "FROM memberships WHERE org_id = CAST(:o AS uuid)",
            o=body["id"],
        )
        assert str(member["user_id"]) == olga.id
        assert member["open_ended"] is True
        assert member["ended_at"] is None
        owner = db.one(
            "SELECT a.principal_id, a.granted_by, upper_inf(a.valid) AS open_ended, "
            "r.builtin_key FROM org_role_assignments a "
            "JOIN org_roles r ON r.id = a.role_id WHERE a.org_id = CAST(:o AS uuid)",
            o=body["id"],
        )
        assert str(owner["principal_id"]) == olga.id
        assert str(owner["granted_by"]) == olga.id
        assert owner["open_ended"] is True
        assert owner["builtin_key"] == "owner"

    def test_the_four_default_roles_are_created_with_the_organization(
        self, client: TestClient, db: Db, account: AccountFactory
    ) -> None:
        olga = account("olga")

        org_id = client.post(ORGS, json={"name": "Acme"}, headers=olga.headers).json()[
            "id"
        ]

        roles = db.rows(
            "SELECT builtin_key, name, deleted_at FROM org_roles "
            "WHERE org_id = CAST(:o AS uuid) ORDER BY id",
            o=org_id,
        )
        assert [row["builtin_key"] for row in roles] == [
            "owner",
            "admin",
            "member",
            "guest",
        ]
        assert [row["name"] for row in roles] == ["Owner", "Admin", "Member", "Guest"]
        assert {row["deleted_at"] for row in roles} == {None}

    def test_the_founder_holds_every_organization_permission_right_away(
        self, client: TestClient, account: AccountFactory
    ) -> None:
        olga = account("olga")
        org_id = client.post(ORGS, json={"name": "Acme"}, headers=olga.headers).json()[
            "id"
        ]

        r = client.get(f"{ORGS}/{org_id}/members/me/permissions", headers=olga.headers)

        assert r.status_code == 200, r.text
        assert len(r.json()["roles"]) == 1
        assert r.json()["permissions"] == sorted(
            [
                "organizations:group.manage",
                "organizations:group.read",
                "organizations:member.invite",
                "organizations:member.read",
                "organizations:member.remove",
                "organizations:organization.update",
                "organizations:role.assign",
                "organizations:role.manage",
                "organizations:role.read",
            ]
        )

    def test_the_name_is_stripped(
        self, client: TestClient, account: AccountFactory
    ) -> None:
        r = client.post(
            ORGS, json={"name": "  Acme GmbH \t"}, headers=account("olga").headers
        )

        assert r.status_code == 201, r.text
        assert r.json()["name"] == "Acme GmbH"

    @pytest.mark.parametrize("length", [1, 100])
    def test_a_name_of_the_allowed_length_is_accepted(
        self, client: TestClient, account: AccountFactory, length: int
    ) -> None:
        r = client.post(
            ORGS, json={"name": "n" * length}, headers=account("olga").headers
        )

        assert r.status_code == 201, r.text

    @pytest.mark.parametrize(
        "body",
        [
            {},
            {"name": ""},
            {"name": "   "},
            {"name": "n" * 101},
            {"name": None},
            {"name": 7},
            {"name": ["Acme"]},
            {"name": "a\x00b"},
            {"name": "Acme", "created_by": str(uuid.uuid4())},
            {"name": "Acme", "id": str(uuid.uuid4())},
        ],
        ids=[
            "missing",
            "empty",
            "blank",
            "too-long",
            "null",
            "number",
            "list",
            "nul-byte",
            "extra-created-by",
            "extra-id",
        ],
    )
    def test_an_invalid_body_is_a_422_and_creates_nothing(
        self,
        client: TestClient,
        db: Db,
        account: AccountFactory,
        body: dict[str, object],
    ) -> None:
        r = client.post(ORGS, json=body, headers=account("olga").headers)

        assert_problem(r, 422, "validation_error")
        assert r.json()["errors"]
        assert db.scalar("SELECT count(*) FROM organizations") == 0

    def test_a_name_that_is_blank_after_stripping_is_refused_even_if_long(
        self, client: TestClient, account: AccountFactory
    ) -> None:
        r = client.post(ORGS, json={"name": " " * 150}, headers=account("olga").headers)

        assert r.status_code == 422, r.text

    def test_a_lone_surrogate_in_the_json_is_a_422(
        self, client: TestClient, db: Db, account: AccountFactory
    ) -> None:
        """No UTF-8 can carry it, so no database row can either."""
        r = client.post(
            ORGS,
            content=b'{"name": "a\\ud800b"}',
            headers={**account("olga").headers, "Content-Type": "application/json"},
        )

        assert_problem(r, 422, "validation_error")
        assert db.scalar("SELECT count(*) FROM organizations") == 0

    def test_a_body_that_is_not_json_is_a_422(
        self, client: TestClient, account: AccountFactory
    ) -> None:
        r = client.post(
            ORGS,
            content=b"{not json",
            headers={**account("olga").headers, "Content-Type": "application/json"},
        )

        assert r.status_code == 422, r.text

    def test_two_organizations_may_share_a_name(
        self, client: TestClient, account: AccountFactory
    ) -> None:
        olga, otto = account("olga"), account("otto")

        first = client.post(ORGS, json={"name": "Acme"}, headers=olga.headers)
        second = client.post(ORGS, json={"name": "Acme"}, headers=otto.headers)

        assert (first.status_code, second.status_code) == (201, 201)
        assert first.json()["id"] != second.json()["id"]

    def test_the_creation_is_audited_for_the_organization_without_the_name(
        self, client: TestClient, db: Db, account: AccountFactory
    ) -> None:
        olga = account("olga")

        org_id = client.post(
            ORGS, json={"name": "Hidden Name AG"}, headers=olga.headers
        ).json()["id"]

        [event] = org_audit_events(db, "organizations.organization_created", org_id)
        assert event["actor_type"] == "user"
        assert str(event["actor_pseudonym"]) == pseudonym_of(db, olga.id)
        assert str(event["org_id"]) == org_id
        assert event["target_ref"] is None
        assert event["ip_address"] is not None
        assert audit_events_mentioning(db, "Hidden Name") == 0

    def test_a_user_may_found_ten_organizations_an_hour_the_eleventh_is_a_429(
        self, client: TestClient, db: Db, account: AccountFactory
    ) -> None:
        olga, otto = account("olga"), account("otto")
        statuses = [
            client.post(
                ORGS, json={"name": f"Org {i}"}, headers=olga.headers
            ).status_code
            for i in range(10)
        ]

        r = client.post(ORGS, json={"name": "Org 11"}, headers=olga.headers)

        assert set(statuses) == {201}
        assert_rate_limited(r, window=3600)
        assert db.scalar("SELECT count(*) FROM organizations") == 10
        # Another user has an own budget.
        other = client.post(ORGS, json={"name": "Org"}, headers=otto.headers)
        assert other.status_code == 201

    def test_a_retry_with_the_same_key_replays_the_201_and_creates_one_organization(
        self, client: TestClient, db: Db, account: AccountFactory
    ) -> None:
        olga = account("olga")
        key = new_idempotency_key()

        first = client.post(
            ORGS, json={"name": "Acme"}, headers=keyed(key, bearer(olga.token))
        )
        retry = client.post(
            ORGS, json={"name": "Acme"}, headers=keyed(key, bearer(olga.token))
        )

        assert first.status_code == 201, first.text
        assert_replayed(first, retry)
        assert db.scalar("SELECT count(*) FROM organizations") == 1
        assert (
            len(
                org_audit_events(
                    db, "organizations.organization_created", first.json()["id"]
                )
            )
            == 1
        )
        (row,) = idempotency_rows(db, key)
        assert row["scope"] == f"user:{olga.id}"


class TestListMine:
    def test_it_lists_the_active_memberships_with_name_and_dates(
        self, client: TestClient, team: Team
    ) -> None:
        r = client.get(ORGS, headers=team.admin.headers)

        assert r.status_code == 200, r.text
        body = r.json()
        assert body["next_cursor"] is None
        [item] = body["items"]
        assert set(item) == {"id", "name", "joined_at", "member_until"}
        assert (item["id"], item["name"]) == (team.org.id, "Acme")
        assert item["member_until"] is None
        assert datetime.fromisoformat(item["joined_at"]) <= datetime.now().astimezone()

    def test_a_user_without_a_membership_gets_an_empty_page(
        self, client: TestClient, team: Team
    ) -> None:
        r = client.get(ORGS, headers=team.outsider.headers)

        assert r.status_code == 200
        assert r.json() == {"items": [], "next_cursor": None}

    @pytest.mark.parametrize(
        "shape",
        [
            ("-2 hours", "-1 hour", False),
            ("-1 hour", None, True),
            ("1 hour", None, False),
        ],
        ids=["ended-by-range", "ended-by-removal", "not-started"],
    )
    def test_a_membership_that_does_not_count_now_is_not_listed(
        self,
        client: TestClient,
        db: Db,
        team: Team,
        shape: tuple[str, str | None, bool],
    ) -> None:
        starts, ends, ended = shape
        former = insert_organization(db, team.owner.id, "Former")
        insert_membership(
            db, former, team.member.id, starts=starts, ends=ends, ended=ended
        )

        r = client.get(ORGS, headers=team.member.headers)

        assert [item["id"] for item in r.json()["items"]] == [team.org.id]

    def test_a_membership_with_a_future_end_is_listed_with_that_end(
        self, client: TestClient, db: Db, team: Team
    ) -> None:
        limited = insert_organization(db, team.owner.id, "Limited")
        insert_membership(db, limited, team.member.id, ends="2 days")

        items = client.get(ORGS, headers=team.member.headers).json()["items"]

        by_id = {item["id"]: item for item in items}
        assert by_id[team.org.id]["member_until"] is None
        until = datetime.fromisoformat(by_id[limited]["member_until"])
        assert (
            timedelta(days=1) < until - datetime.now().astimezone() < timedelta(days=3)
        )

    def test_the_newest_membership_comes_first_and_the_pages_follow_the_cursor(
        self, client: TestClient, db: Db, account: AccountFactory
    ) -> None:
        olga = account("olga")
        org_ids = []
        for i in range(5):
            org_id = insert_organization(db, olga.id, f"Org {i}")
            insert_membership(db, org_id, olga.id)
            org_ids.append(org_id)

        first = client.get(ORGS, params={"limit": 2}, headers=olga.headers).json()
        second = client.get(
            ORGS,
            params={"limit": 2, "cursor": first["next_cursor"]},
            headers=olga.headers,
        ).json()
        third = client.get(
            ORGS,
            params={"limit": 2, "cursor": second["next_cursor"]},
            headers=olga.headers,
        ).json()

        paged = [
            item["id"] for page in (first, second, third) for item in page["items"]
        ]
        assert paged == list(reversed(org_ids))
        assert [len(page["items"]) for page in (first, second, third)] == [2, 2, 1]
        assert third["next_cursor"] is None

    @pytest.mark.parametrize(
        "params",
        [{"limit": 0}, {"limit": 101}, {"limit": "x"}, {"cursor": "not-a-cursor"}],
        ids=["zero", "too-big", "not-a-number", "bad-cursor"],
    )
    def test_invalid_paging_is_a_422(
        self, client: TestClient, team: Team, params: dict[str, str | int]
    ) -> None:
        r = client.get(ORGS, params=params, headers=team.owner.headers)

        assert_problem(r, 422, "validation_error")

    def test_the_listing_does_not_show_other_users_organizations(
        self, client: TestClient, db: Db, team: Team
    ) -> None:
        insert_organization(db, team.outsider.id, "Others")

        r = client.get(ORGS, headers=team.owner.headers)

        assert [item["id"] for item in r.json()["items"]] == [team.org.id]


class TestGet:
    @pytest.mark.parametrize("role", ["owner", "admin", "member", "guest"])
    def test_every_member_reads_the_organization(
        self, client: TestClient, team: Team, role: str
    ) -> None:
        caller = getattr(team, role)

        r = client.get(team.org.url, headers=caller.headers)

        assert r.status_code == 200, r.text
        assert set(r.json()) == {"id", "name", "created_at", "updated_at"}
        assert (r.json()["id"], r.json()["name"]) == (team.org.id, "Acme")


class TestRename:
    def test_an_admin_renames_the_organization(
        self, client: TestClient, db: Db, team: Team
    ) -> None:
        r = client.patch(
            team.org.url, json={"name": " Acme Inc "}, headers=team.admin.headers
        )

        assert r.status_code == 200, r.text
        assert r.json()["name"] == "Acme Inc"
        assert db.scalar("SELECT name FROM organizations") == "Acme Inc"
        assert (
            client.get(team.org.url, headers=team.guest.headers).json()["name"]
            == "Acme Inc"
        )

    def test_it_is_audited_with_actor_and_organization_but_not_the_name(
        self, client: TestClient, db: Db, team: Team
    ) -> None:
        client.patch(
            team.org.url, json={"name": "Secret Rename"}, headers=team.admin.headers
        )

        [event] = org_audit_events(
            db, "organizations.organization_renamed", team.org.id
        )
        assert str(event["actor_pseudonym"]) == pseudonym_of(db, team.admin.id)
        assert str(event["org_id"]) == team.org.id
        assert audit_events_mentioning(db, "Secret Rename") == 0

    @pytest.mark.parametrize(
        "body",
        [
            {},
            {"name": ""},
            {"name": "  "},
            {"name": "n" * 101},
            {"name": "a\x00b"},
            {"name": "x", "id": "y"},
        ],
        ids=["missing", "empty", "blank", "too-long", "nul-byte", "extra-field"],
    )
    def test_an_invalid_body_is_a_422_and_changes_nothing(
        self, client: TestClient, db: Db, team: Team, body: dict[str, object]
    ) -> None:
        r = client.patch(team.org.url, json=body, headers=team.owner.headers)

        assert_problem(r, 422, "validation_error")
        assert db.scalar("SELECT name FROM organizations") == "Acme"
        assert (
            org_audit_events(db, "organizations.organization_renamed", team.org.id)
            == []
        )

    @pytest.mark.parametrize("role", ["member", "guest"])
    def test_a_member_without_the_permission_cannot_rename(
        self, client: TestClient, db: Db, team: Team, role: str
    ) -> None:
        caller = getattr(team, role)

        r = client.patch(team.org.url, json={"name": "Taken"}, headers=caller.headers)

        assert_problem(r, 403, "permission_denied")
        assert db.scalar("SELECT name FROM organizations") == "Acme"

    def test_the_rate_limit_is_thirty_a_minute_per_user(
        self, client: TestClient, team: Team
    ) -> None:
        statuses = {
            client.patch(
                team.org.url, json={"name": f"N{i}"}, headers=team.owner.headers
            ).status_code
            for i in range(30)
        }

        r = client.patch(team.org.url, json={"name": "N31"}, headers=team.owner.headers)

        assert statuses == {200}
        assert_rate_limited(r, window=60)

    def test_a_retry_with_the_same_key_replays_the_answer_and_audits_once(
        self, client: TestClient, db: Db, team: Team
    ) -> None:
        key = new_idempotency_key()
        headers = keyed(key, bearer(team.admin.token))

        first = client.patch(team.org.url, json={"name": "Once"}, headers=headers)
        retry = client.patch(team.org.url, json={"name": "Once"}, headers=headers)

        assert first.status_code == 200, first.text
        assert_replayed(first, retry)
        assert (
            len(org_audit_events(db, "organizations.organization_renamed", team.org.id))
            == 1
        )

    def test_a_replay_is_checked_again_so_a_lost_role_gets_no_answer(
        self, client: TestClient, db: Db, team: Team
    ) -> None:
        """The permission check runs before the replay: a stored 200 is not a pass."""
        key = new_idempotency_key()
        headers = keyed(key, bearer(team.admin.token))
        first = client.patch(team.org.url, json={"name": "Once"}, headers=headers)
        assert first.status_code == 200
        db.execute(
            "UPDATE org_role_assignments SET revoked_at = now() "
            "WHERE principal_id = CAST(:u AS uuid)",
            u=team.admin.id,
        )

        retry = client.patch(team.org.url, json={"name": "Once"}, headers=headers)

        assert_problem(retry, 403, "permission_denied")
        assert "Idempotent-Replayed" not in retry.headers

    def test_a_replay_after_leaving_the_organization_is_a_404(
        self, client: TestClient, db: Db, team: Team
    ) -> None:
        key = new_idempotency_key()
        headers = keyed(key, bearer(team.admin.token))
        client.patch(team.org.url, json={"name": "Once"}, headers=headers)
        db.execute(
            "UPDATE memberships SET ended_at = now() WHERE user_id = CAST(:u AS uuid)",
            u=team.admin.id,
        )

        retry = client.patch(team.org.url, json={"name": "Once"}, headers=headers)

        assert_problem(retry, 404, "organization_not_found")

    def test_two_organizations_are_renamed_independently(
        self,
        client: TestClient,
        account: AccountFactory,
        found_org: OrgFactory,
        join: JoinFunction,
        team: Team,
    ) -> None:
        other = found_org(account("zed"), "Zeds")
        join(other, team.admin, "member")

        r = client.patch(
            team.org.url, json={"name": "Renamed"}, headers=team.admin.headers
        )

        assert r.status_code == 200
        assert (
            client.get(other.url, headers=team.admin.headers).json()["name"] == "Zeds"
        )
