"""Inviting an address into an organization, listing and revoking invitations.

An invitation never creates an account or a session. The admin names an
address and one role (never `owner`); the address gets a mail with a link.
A second invitation to the same address replaces the open one. The answer is
the same whether the address has an account or not.
"""

import uuid
from collections.abc import Mapping
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from httpx2 import Response

from app.core import hash_token, hit
from tests.helpers import (
    INVITATIONS,
    CapturedEmails,
    Db,
    assert_problem,
    assert_rate_limited,
    assert_replayed,
    audit_events_mentioning,
    bearer,
    call_in_app,
    db_clock,
    insert_invitation,
    keyed,
    new_idempotency_key,
    org_audit_events,
    pseudonym_of,
    run_parallel,
)
from tests.integration.modules.organizations.conftest import (
    Account,
    AccountFactory,
    Duo,
    InviteFunction,
    Org,
    OrgFactory,
    SettingFunction,
    Team,
)

RESPONSE_KEYS = {
    "id",
    "email",
    "role_id",
    "status",
    "invited_by",
    "created_at",
    "expires_at",
    "ended_at",
    "ended_by",
}
DAY = timedelta(days=1)
# The database clock steps back by about a second in Docker Desktop and the
# host's differs by more; a week is checked to the minute.
CLOCK_SLACK = timedelta(minutes=1)


def _create(
    client: TestClient,
    org: Org,
    caller: Account,
    email: str = "new@example.com",
    role: str = "member",
    *,
    headers: dict[str, str] | None = None,
) -> Response:
    return client.post(
        f"{org.url}/invitations",
        json={"email": email, "role_id": org.roles[role]},
        headers=headers or caller.headers,
    )


def _revoke(
    client: TestClient, org: Org, caller: Account, invitation_id: str
) -> Response:
    return client.post(
        f"{org.url}/invitations/{invitation_id}/revoke", headers=caller.headers
    )


def _row(db: Db, invitation_id: str) -> Mapping[str, object]:
    return db.one(
        "SELECT org_id, email, role_id, invited_by, token_hash, expires_at, "
        "ended_at, ended_by, end_reason, accepted_user_id "
        "FROM invitations WHERE id = CAST(:i AS uuid)",
        i=invitation_id,
    )


def _expires_at(db: Db, invitation_id: str) -> datetime:
    value = _row(db, invitation_id)["expires_at"]
    assert isinstance(value, datetime)
    return value


def _count(db: Db, org: Org, *, open_only: bool = False) -> int:
    sql = "SELECT count(*) FROM invitations WHERE org_id = CAST(:o AS uuid)"
    if open_only:
        sql += " AND ended_at IS NULL"
    return int(db.scalar(sql, o=org.id))


def _lookup(client: TestClient, token: str) -> Response:
    return client.post(f"{INVITATIONS}/lookup", json={"token": token})


class TestCreate:
    def test_an_admin_invites_an_address_with_a_role(
        self, client: TestClient, db: Db, team: Team
    ) -> None:
        before = db_clock(db)

        r = _create(client, team.org, team.admin, "newcomer@example.com", "guest")

        assert r.status_code == 201, r.text
        body = r.json()
        assert set(body) == RESPONSE_KEYS
        assert body["email"] == "newcomer@example.com"
        assert body["role_id"] == team.org.roles["guest"]
        assert body["status"] == "pending"
        assert body["invited_by"] == team.admin.id
        assert body["ended_at"] is None
        assert body["ended_by"] is None
        row = _row(db, body["id"])
        assert str(row["org_id"]) == team.org.id
        assert str(row["invited_by"]) == team.admin.id
        assert row["end_reason"] is None
        assert row["accepted_user_id"] is None
        assert abs(_expires_at(db, body["id"]) - (before + 7 * DAY)) < CLOCK_SLACK

    def test_the_owner_may_invite_too(self, client: TestClient, team: Team) -> None:
        r = _create(client, team.org, team.owner, role="admin")

        assert r.status_code == 201, r.text

    def test_the_invitation_lasts_as_many_days_as_the_runtime_setting_says(
        self, client: TestClient, db: Db, duo: Duo, set_setting: SettingFunction
    ) -> None:
        set_setting("organizations.invitation_days", 3)
        before = db_clock(db)

        r = _create(client, duo.org, duo.owner)

        assert r.status_code == 201, r.text
        assert abs(_expires_at(db, r.json()["id"]) - (before + 3 * DAY)) < CLOCK_SLACK

    def test_the_response_carries_no_token(
        self, client: TestClient, db: Db, team: Team
    ) -> None:
        r = _create(client, team.org, team.admin)

        stored_hash = str(_row(db, r.json()["id"])["token_hash"])
        assert "token" not in r.text
        assert stored_hash not in r.text

    def test_it_is_audited_without_the_address(
        self, client: TestClient, db: Db, team: Team
    ) -> None:
        r = _create(client, team.org, team.admin, "secret.person@example.com")

        [event] = org_audit_events(db, "organizations.invitation_created", team.org.id)
        assert str(event["actor_pseudonym"]) == pseudonym_of(db, team.admin.id)
        assert event["details"] == {
            "invitation_id": r.json()["id"],
            "role_id": team.org.roles["member"],
        }
        assert event["ip_address"] is not None
        assert audit_events_mentioning(db, "secret.person") == 0

    def test_the_address_is_stored_in_lower_case(
        self, client: TestClient, team: Team
    ) -> None:
        r = _create(client, team.org, team.admin, "Mixed.Case@Example.COM")

        assert r.json()["email"] == "mixed.case@example.com"

    def test_the_mail_is_queued_with_the_invitation_and_nothing_else(
        self, client: TestClient, db: Db, team: Team
    ) -> None:
        r = _create(client, team.org, team.admin, "queued@example.com")

        [message] = db.rows(
            "SELECT payload FROM outbox "
            "WHERE topic = 'organizations.invitation_created'"
        )
        assert message["payload"] == {"invitation_id": r.json()["id"]}

    @pytest.mark.parametrize(
        "body",
        [
            {},
            {"role_id": "{role}"},
            {"email": "a@example.com"},
            {"email": "not-an-address", "role_id": "{role}"},
            {"email": "", "role_id": "{role}"},
            {"email": "a b@example.com", "role_id": "{role}"},
            {"email": "a@example.com", "role_id": "not-a-uuid"},
            {"email": "a@example.com", "role_id": None},
            {"email": ["a@example.com"], "role_id": "{role}"},
            {"email": "a" * 250 + "@example.com", "role_id": "{role}"},
            {"email": "a@example.com", "role_id": "{role}", "token": "x"},
            {"email": "a@example.com", "role_id": "{role}", "invited_by": "x"},
            {"email": "a@example.com", "role_id": "{role}", "status": "accepted"},
        ],
        ids=[
            "empty",
            "no-email",
            "no-role",
            "bad-email",
            "blank-email",
            "space-in-email",
            "bad-role",
            "null-role",
            "email-list",
            "oversized-email",
            "unknown-token-field",
            "unknown-invited-by-field",
            "unknown-status-field",
        ],
    )
    def test_invalid_input_is_a_422_and_writes_nothing(
        self, client: TestClient, db: Db, team: Team, body: dict[str, object]
    ) -> None:
        body = {
            key: team.org.roles["member"] if value == "{role}" else value
            for key, value in body.items()
        }

        r = client.post(
            f"{team.org.url}/invitations", json=body, headers=team.admin.headers
        )

        assert_problem(r, 422, "validation_error")
        assert _count(db, team.org) == 0

    def test_the_owner_role_cannot_be_given_by_invitation(
        self, client: TestClient, db: Db, captured_emails: CapturedEmails, team: Team
    ) -> None:
        r = _create(client, team.org, team.owner, role="owner")

        assert_problem(r, 400, "owner_not_invitable")
        assert _count(db, team.org) == 0
        assert captured_emails.of_kind("invitation") == []

    def test_an_unknown_role_is_a_404(self, client: TestClient, team: Team) -> None:
        r = client.post(
            f"{team.org.url}/invitations",
            json={"email": "a@example.com", "role_id": str(uuid.uuid4())},
            headers=team.admin.headers,
        )

        assert_problem(r, 404, "role_not_found")

    def test_a_role_of_another_organization_is_a_404(
        self,
        client: TestClient,
        db: Db,
        account: AccountFactory,
        found_org: OrgFactory,
        team: Team,
    ) -> None:
        elsewhere = found_org(account("zed"), "Zeds")

        r = client.post(
            f"{team.org.url}/invitations",
            json={"email": "a@example.com", "role_id": elsewhere.roles["member"]},
            headers=team.admin.headers,
        )

        assert_problem(r, 404, "role_not_found")
        assert _count(db, team.org) == 0

    @pytest.mark.usefixtures("member_holds_more")
    def test_a_role_that_holds_more_than_the_caller_is_refused(
        self, client: TestClient, db: Db, team: Team
    ) -> None:
        """The member role holds the probe permission, the admin role does not."""
        r = _create(client, team.org, team.admin, role="member")

        assert_problem(r, 403, "role_exceeds_own_permissions")
        assert _count(db, team.org) == 0

    @pytest.mark.usefixtures("member_holds_more")
    def test_an_owner_may_give_a_role_that_holds_more_than_an_admin(
        self, client: TestClient, team: Team
    ) -> None:
        r = _create(client, team.org, team.owner, role="member")

        assert r.status_code == 201, r.text

    @pytest.mark.parametrize("who", ["member", "guest", "outsider"])
    def test_only_a_holder_of_the_permission_invites(
        self, client: TestClient, db: Db, team: Team, who: str
    ) -> None:
        caller: Account = getattr(team, who)

        r = _create(client, team.org, caller)

        if who == "outsider":
            assert_problem(r, 404, "organization_not_found")
        else:
            assert_problem(r, 403, "permission_denied")
        assert _count(db, team.org) == 0


class TestTheAnswerHidesWhoHasAnAccount:
    def test_an_unknown_a_registered_and_a_member_address_get_the_same_answer(
        self, client: TestClient, team: Team
    ) -> None:
        unknown = _create(client, team.org, team.admin, "nobody@example.com")
        registered = _create(client, team.org, team.admin, team.outsider.email)
        member = _create(client, team.org, team.admin, team.member.email)

        assert (unknown.status_code, registered.status_code, member.status_code) == (
            201,
            201,
            201,
        )
        assert set(unknown.json()) == set(registered.json()) == set(member.json())
        assert {r.json()["status"] for r in (unknown, registered, member)} == {
            "pending"
        }

    def test_a_mail_goes_to_each_of_them(
        self, client: TestClient, captured_emails: CapturedEmails, team: Team
    ) -> None:
        addresses = ["nobody@example.com", team.outsider.email, team.member.email]
        for address in addresses:
            _create(client, team.org, team.admin, address)

        sent = captured_emails.of_kind("invitation")
        assert sorted(m.to for m in sent) == sorted(addresses)


class TestSupersede:
    def test_a_new_invitation_ends_the_open_one_to_the_same_address(
        self, db: Db, invite: InviteFunction, team: Team
    ) -> None:
        old = invite(team.org, team.admin, "twice@example.com", "guest")

        new = invite(team.org, team.owner, "twice@example.com", "member")

        assert new.id != old.id
        row = _row(db, old.id)
        assert row["end_reason"] == "superseded"
        assert row["ended_at"] is not None
        assert str(row["ended_by"]) == team.owner.id
        assert _row(db, new.id)["end_reason"] is None
        assert _count(db, team.org, open_only=True) == 1

    def test_the_old_link_stops_working_and_the_new_one_works(
        self, client: TestClient, invite: InviteFunction, team: Team
    ) -> None:
        old = invite(team.org, team.admin, "twice@example.com")
        new = invite(team.org, team.admin, "twice@example.com", "guest")

        assert_problem(_lookup(client, old.token), 400, "invitation_invalid")
        r = _lookup(client, new.token)
        assert r.status_code == 200, r.text
        assert r.json()["role"]["key"] == "guest"

    def test_the_address_is_compared_in_lower_case(
        self, db: Db, invite: InviteFunction, team: Team
    ) -> None:
        old = invite(team.org, team.admin, "twice@example.com")

        invite(team.org, team.admin, "TWICE@Example.com")

        assert _row(db, old.id)["end_reason"] == "superseded"

    def test_another_address_or_another_organization_is_not_touched(
        self,
        db: Db,
        account: AccountFactory,
        found_org: OrgFactory,
        invite: InviteFunction,
        team: Team,
    ) -> None:
        zed = account("zed")
        elsewhere = found_org(zed, "Zeds")
        other_address = invite(team.org, team.admin, "other@example.com")
        other_org = invite(elsewhere, zed, "twice@example.com")

        invite(team.org, team.admin, "twice@example.com")

        assert _row(db, other_address.id)["end_reason"] is None
        assert _row(db, other_org.id)["end_reason"] is None

    def test_an_ended_invitation_is_not_replaced_again(
        self, client: TestClient, db: Db, invite: InviteFunction, team: Team
    ) -> None:
        revoked = invite(team.org, team.admin, "again@example.com")
        assert _revoke(client, team.org, team.admin, revoked.id).status_code == 200

        invite(team.org, team.admin, "again@example.com")

        assert _row(db, revoked.id)["end_reason"] == "revoked"

    def test_an_invitation_that_ran_out_is_replaced_too(
        self, client: TestClient, db: Db, team: Team
    ) -> None:
        """An expired invitation still holds the unique slot of its address."""
        old = insert_invitation(
            db,
            team.org.id,
            "late@example.com",
            team.org.roles["member"],
            team.admin.id,
            expires="-1 hour",
        )

        r = _create(client, team.org, team.admin, "late@example.com")

        assert r.status_code == 201, r.text
        assert _row(db, old)["end_reason"] == "superseded"

    def test_concurrent_invitations_to_one_address_leave_one_open(
        self, client: TestClient, db: Db, team: Team
    ) -> None:
        """The unique index answers a lost race with 409, never with two open rows."""
        results = run_parallel(
            4, lambda _: _create(client, team.org, team.admin, "race@example.com")
        )

        assert {r.status_code for r in results} <= {201, 409}
        assert any(r.status_code == 201 for r in results)
        for r in results:
            if r.status_code == 409:
                assert r.json()["code"] == "invitation_conflict"
        assert _count(db, team.org, open_only=True) == 1


class TestOpenLimit:
    def test_an_organization_over_the_limit_gets_409(
        self, client: TestClient, db: Db, team: Team, set_setting: SettingFunction
    ) -> None:
        set_setting("organizations.open_invitations_max", 2)
        assert _create(client, team.org, team.admin, "a@example.com").status_code == 201
        assert _create(client, team.org, team.admin, "b@example.com").status_code == 201

        r = _create(client, team.org, team.admin, "c@example.com")

        assert_problem(r, 409, "invitation_limit_reached")
        assert _count(db, team.org) == 2

    def test_a_new_invitation_to_an_address_that_is_open_already_fits_at_the_limit(
        self, client: TestClient, team: Team, set_setting: SettingFunction
    ) -> None:
        set_setting("organizations.open_invitations_max", 1)
        assert _create(client, team.org, team.admin, "a@example.com").status_code == 201

        r = _create(client, team.org, team.admin, "a@example.com", "guest")

        assert r.status_code == 201, r.text

    def test_ended_and_expired_invitations_do_not_count(
        self, client: TestClient, db: Db, team: Team, set_setting: SettingFunction
    ) -> None:
        set_setting("organizations.open_invitations_max", 1)
        role = team.org.roles["member"]
        for reason in ("revoked", "declined", "accepted", "superseded"):
            insert_invitation(
                db,
                team.org.id,
                f"{reason}@example.com",
                role,
                team.admin.id,
                ended="-1 hour",
                reason=reason,
            )
        insert_invitation(
            db, team.org.id, "late@example.com", role, team.admin.id, expires="-1 hour"
        )

        r = _create(client, team.org, team.admin, "fresh@example.com")

        assert r.status_code == 201, r.text

    def test_the_limit_is_per_organization(
        self,
        client: TestClient,
        account: AccountFactory,
        found_org: OrgFactory,
        team: Team,
        set_setting: SettingFunction,
    ) -> None:
        set_setting("organizations.open_invitations_max", 1)
        zed = account("zed")
        elsewhere = found_org(zed, "Zeds")
        assert _create(client, team.org, team.admin, "a@example.com").status_code == 201

        r = _create(client, elsewhere, zed, "a@example.com")

        assert r.status_code == 201, r.text


class TestRateLimits:
    def test_a_user_may_send_20_invitations_an_hour(
        self, client: TestClient, db: Db, team: Team
    ) -> None:
        statuses = {
            _create(client, team.org, team.admin, f"n{i}@example.com").status_code
            for i in range(20)
        }

        r = _create(client, team.org, team.admin, "n20@example.com")

        assert statuses == {201}
        assert_rate_limited(r, window=3600)
        assert _count(db, team.org) == 20

    def test_another_user_is_not_limited_by_the_first(
        self, client: TestClient, team: Team
    ) -> None:
        for i in range(20):
            _create(client, team.org, team.admin, f"n{i}@example.com")

        r = _create(client, team.org, team.owner, "other@example.com")

        assert r.status_code == 201, r.text

    def test_an_organization_may_send_100_invitations_a_day(
        self,
        client: TestClient,
        db: Db,
        account: AccountFactory,
        found_org: OrgFactory,
        team: Team,
    ) -> None:
        """Five users would be needed to reach it through the API; count it directly.

        The counter is the one the service uses (policy and key), so a
        renamed policy or a different key fails here.
        """

        async def fill() -> None:
            for _ in range(100):
                await hit("organizations.invite.org", "100/day", key=team.org.id)

        call_in_app(client, fill)

        r = _create(client, team.org, team.admin, "late@example.com")

        assert_rate_limited(r, window=86400)
        assert _count(db, team.org) == 0
        zed = account("zed")
        elsewhere = found_org(zed, "Zeds")
        assert _create(client, elsewhere, zed, "a@example.com").status_code == 201

    def test_a_refused_invitation_tells_nothing_about_the_address(
        self, client: TestClient, team: Team
    ) -> None:
        for i in range(20):
            _create(client, team.org, team.admin, f"n{i}@example.com")

        known = _create(client, team.org, team.admin, team.member.email)
        unknown = _create(client, team.org, team.admin, "nobody@example.com")

        assert known.status_code == unknown.status_code == 429
        assert known.json()["detail"] == unknown.json()["detail"]


class TestIdempotency:
    def test_a_retry_with_the_same_key_replays_the_201_and_invites_once(
        self,
        client: TestClient,
        db: Db,
        captured_emails: CapturedEmails,
        team: Team,
    ) -> None:
        headers = keyed(new_idempotency_key(), bearer(team.admin.token))

        first = _create(
            client, team.org, team.admin, "once@example.com", headers=headers
        )
        retry = _create(
            client, team.org, team.admin, "once@example.com", headers=headers
        )

        assert first.status_code == 201, first.text
        assert_replayed(first, retry)
        assert _count(db, team.org) == 1
        assert (
            len(org_audit_events(db, "organizations.invitation_created", team.org.id))
            == 1
        )
        assert len(captured_emails.of_kind("invitation")) == 1

    def test_a_replay_is_checked_again_so_a_demoted_admin_gets_403(
        self, client: TestClient, db: Db, team: Team
    ) -> None:
        headers = keyed(new_idempotency_key(), bearer(team.admin.token))
        assert (
            _create(
                client, team.org, team.admin, "once@example.com", headers=headers
            ).status_code
            == 201
        )
        db.execute(
            "UPDATE org_role_assignments SET revoked_at = now() "
            "WHERE principal_id = CAST(:u AS uuid)",
            u=team.admin.id,
        )

        retry = _create(
            client, team.org, team.admin, "once@example.com", headers=headers
        )

        assert_problem(retry, 403, "permission_denied")
        assert "Idempotent-Replayed" not in retry.headers


class TestList:
    def test_the_open_invitations_are_listed_newest_first(
        self, client: TestClient, invite: InviteFunction, team: Team
    ) -> None:
        first = invite(team.org, team.admin, "a@example.com")
        second = invite(team.org, team.owner, "b@example.com", "guest")

        r = client.get(f"{team.org.url}/invitations", headers=team.admin.headers)

        assert r.status_code == 200, r.text
        body = r.json()
        assert body["next_cursor"] is None
        assert [item["id"] for item in body["items"]] == [second.id, first.id]
        assert all(set(item) == RESPONSE_KEYS for item in body["items"])
        assert {item["status"] for item in body["items"]} == {"pending"}

    def test_closed_ones_are_hidden_unless_asked_for(
        self, client: TestClient, db: Db, invite: InviteFunction, team: Team
    ) -> None:
        role = team.org.roles["member"]
        open_one = invite(team.org, team.admin, "open@example.com")
        revoked = invite(team.org, team.admin, "revoked@example.com")
        _revoke(client, team.org, team.admin, revoked.id)
        replaced = invite(team.org, team.admin, "replaced@example.com")
        invite(team.org, team.admin, "replaced@example.com")
        accepted = insert_invitation(
            db, team.org.id, "accepted@example.com", role, team.admin.id,
            ended="-1 hour", reason="accepted", accepted_user_id=team.member.id,
        )  # fmt: skip
        declined = insert_invitation(
            db, team.org.id, "declined@example.com", role, team.admin.id,
            ended="-1 hour", reason="declined",
        )  # fmt: skip
        late = insert_invitation(
            db, team.org.id, "late@example.com", role, team.admin.id, expires="-1 hour"
        )
        url = f"{team.org.url}/invitations"

        default = client.get(url, headers=team.admin.headers).json()["items"]
        everything = client.get(
            url, params={"include_closed": True}, headers=team.admin.headers
        ).json()["items"]

        assert {i["email"] for i in default} == {
            "open@example.com",
            "replaced@example.com",
        }
        assert replaced.id not in {i["id"] for i in default}
        statuses = {i["id"]: i["status"] for i in everything}
        assert statuses[open_one.id] == "pending"
        assert statuses[revoked.id] == "revoked"
        assert statuses[replaced.id] == "superseded"
        assert statuses[accepted] == "accepted"
        assert statuses[declined] == "declined"
        assert statuses[late] == "expired"
        assert len(everything) == 7

    def test_only_the_organizations_own_invitations_are_listed(
        self,
        client: TestClient,
        account: AccountFactory,
        found_org: OrgFactory,
        invite: InviteFunction,
        team: Team,
    ) -> None:
        zed = account("zed")
        elsewhere = found_org(zed, "Zeds")
        invite(elsewhere, zed, "zeds-guest@example.com")
        mine = invite(team.org, team.admin, "mine@example.com")

        r = client.get(f"{team.org.url}/invitations", headers=team.admin.headers)

        assert [i["id"] for i in r.json()["items"]] == [mine.id]

    def test_the_pages_follow_the_cursor(
        self, client: TestClient, invite: InviteFunction, team: Team
    ) -> None:
        ids = [invite(team.org, team.admin, f"n{i}@example.com").id for i in range(3)]
        url = f"{team.org.url}/invitations"

        first = client.get(url, params={"limit": 2}, headers=team.admin.headers).json()
        second = client.get(
            url,
            params={"limit": 2, "cursor": first["next_cursor"]},
            headers=team.admin.headers,
        ).json()

        assert [i["id"] for i in first["items"]] == [ids[2], ids[1]]
        assert first["next_cursor"] is not None
        assert [i["id"] for i in second["items"]] == [ids[0]]
        assert second["next_cursor"] is None

    @pytest.mark.parametrize(
        "params",
        [
            {"limit": 0},
            {"limit": 101},
            {"cursor": "junk"},
            {"include_closed": "maybe"},
        ],
        ids=["zero", "too-big", "bad-cursor", "bad-flag"],
    )
    def test_invalid_paging_or_filter_is_a_422(
        self, client: TestClient, team: Team, params: dict[str, str | int]
    ) -> None:
        r = client.get(
            f"{team.org.url}/invitations", params=params, headers=team.admin.headers
        )

        assert_problem(r, 422, "validation_error")

    def test_no_list_entry_carries_a_token(
        self, client: TestClient, invite: InviteFunction, team: Team
    ) -> None:
        invited = invite(team.org, team.admin, "a@example.com")

        text = client.get(
            f"{team.org.url}/invitations", headers=team.admin.headers
        ).text

        assert invited.token not in text
        assert hash_token(invited.token) not in text


class TestRevoke:
    def test_an_admin_revokes_an_open_invitation(
        self, client: TestClient, db: Db, invite: InviteFunction, team: Team
    ) -> None:
        invited = invite(team.org, team.owner, "a@example.com")

        r = _revoke(client, team.org, team.admin, invited.id)

        assert r.status_code == 200, r.text
        body = r.json()
        assert set(body) == RESPONSE_KEYS
        assert body["status"] == "revoked"
        assert body["id"] == invited.id
        assert body["ended_by"] == team.admin.id
        assert body["ended_at"] is not None
        row = _row(db, invited.id)
        assert row["end_reason"] == "revoked"
        assert str(row["ended_by"]) == team.admin.id

    def test_the_link_answers_invitation_invalid_afterwards(
        self, client: TestClient, invite: InviteFunction, team: Team
    ) -> None:
        invited = invite(team.org, team.admin, "a@example.com")
        assert _lookup(client, invited.token).status_code == 200

        _revoke(client, team.org, team.admin, invited.id)

        assert_problem(_lookup(client, invited.token), 400, "invitation_invalid")

    def test_it_is_audited_without_the_address(
        self, client: TestClient, db: Db, invite: InviteFunction, team: Team
    ) -> None:
        invited = invite(team.org, team.owner, "private@example.com")

        _revoke(client, team.org, team.admin, invited.id)

        [event] = org_audit_events(db, "organizations.invitation_revoked", team.org.id)
        assert str(event["actor_pseudonym"]) == pseudonym_of(db, team.admin.id)
        assert event["details"] == {"invitation_id": invited.id}
        assert event["ip_address"] is not None
        assert audit_events_mentioning(db, "private@example.com") == 0

    def test_a_second_revoke_is_a_404(
        self, client: TestClient, invite: InviteFunction, team: Team
    ) -> None:
        invited = invite(team.org, team.admin, "a@example.com")
        assert _revoke(client, team.org, team.admin, invited.id).status_code == 200

        assert_problem(
            _revoke(client, team.org, team.admin, invited.id),
            404,
            "invitation_not_found",
        )

    @pytest.mark.parametrize("reason", ["accepted", "declined", "superseded"])
    def test_an_invitation_that_ended_another_way_is_a_404(
        self, client: TestClient, db: Db, team: Team, reason: str
    ) -> None:
        invitation_id = insert_invitation(
            db,
            team.org.id,
            "a@example.com",
            team.org.roles["member"],
            team.admin.id,
            ended="-1 hour",
            reason=reason,
        )

        r = _revoke(client, team.org, team.admin, invitation_id)

        assert_problem(r, 404, "invitation_not_found")
        assert _row(db, invitation_id)["end_reason"] == reason

    def test_an_unknown_id_is_a_404_and_a_malformed_one_a_422(
        self, client: TestClient, team: Team
    ) -> None:
        assert_problem(
            _revoke(client, team.org, team.admin, str(uuid.uuid4())),
            404,
            "invitation_not_found",
        )
        assert_problem(
            _revoke(client, team.org, team.admin, "not-a-uuid"), 422, "validation_error"
        )

    def test_an_invitation_of_another_organization_is_a_404_and_stays_open(
        self,
        client: TestClient,
        db: Db,
        account: AccountFactory,
        found_org: OrgFactory,
        invite: InviteFunction,
        team: Team,
    ) -> None:
        """BOLA: Adam administers Acme and names an invitation of Zeds."""
        zed = account("zed")
        elsewhere = found_org(zed, "Zeds")
        foreign = invite(elsewhere, zed, "a@example.com")

        r = _revoke(client, team.org, team.admin, foreign.id)

        assert_problem(r, 404, "invitation_not_found")
        assert _row(db, foreign.id)["end_reason"] is None
        assert _lookup(client, foreign.token).status_code == 200

    def test_a_retry_with_the_same_key_replays_the_answer_and_revokes_once(
        self, client: TestClient, db: Db, invite: InviteFunction, team: Team
    ) -> None:
        invited = invite(team.org, team.admin, "a@example.com")
        headers = keyed(new_idempotency_key(), bearer(team.admin.token))
        url = f"{team.org.url}/invitations/{invited.id}/revoke"

        first = client.post(url, headers=headers)
        retry = client.post(url, headers=headers)

        assert first.status_code == 200, first.text
        assert_replayed(first, retry)
        assert (
            len(org_audit_events(db, "organizations.invitation_revoked", team.org.id))
            == 1
        )

    def test_the_route_is_rate_limited_per_user(
        self, client: TestClient, team: Team
    ) -> None:
        """30 a minute; the 31st is a 429 with `Retry-After`."""
        statuses = {
            _revoke(client, team.org, team.admin, str(uuid.uuid4())).status_code
            for _ in range(30)
        }

        r = _revoke(client, team.org, team.admin, str(uuid.uuid4()))

        assert statuses == {404}
        assert_rate_limited(r, window=60)
