"""`POST /invitations/lookup`: what an invitation link offers before anyone signs in.

The route is public: the token is the credential. It answers with the
organization, the role, the inviter and the invited address, or with a 400
whose code says why the link is no use: `invitation_invalid` (unknown,
revoked or replaced), `invitation_expired`, `invitation_used` (accepted or
declined). It has no side effect.
"""

import logging
import secrets

import pytest
from fastapi.testclient import TestClient
from httpx2 import Response

from tests.helpers import (
    INVITATIONS,
    Db,
    assert_problem,
    assert_rate_limited,
    insert_invitation,
    log_events,
    log_text,
)
from tests.integration.modules.organizations.conftest import (
    Duo,
    InviteFunction,
)

DETAILS_KEYS = {"id", "email", "organization", "role", "invited_by", "expires_at"}
OTTO = "otto@example.com"


def _lookup(client: TestClient, token: str) -> Response:
    return client.post(f"{INVITATIONS}/lookup", json={"token": token})


def _without_request_id(r: Response) -> dict[str, object]:
    body: dict[str, object] = r.json()
    return {key: value for key, value in body.items() if key != "request_id"}


class TestAnswer:
    def test_a_valid_link_shows_organization_role_inviter_and_address(
        self, client: TestClient, db: Db, duo: Duo, invite: InviteFunction
    ) -> None:
        db.execute(
            "UPDATE users SET display_name = 'Olga Owner' WHERE username = 'olga'"
        )
        invited = invite(duo.org, duo.owner, OTTO, "guest")

        r = _lookup(client, invited.token)

        assert r.status_code == 200, r.text
        body = r.json()
        assert set(body) == DETAILS_KEYS
        assert body["id"] == invited.id
        assert body["email"] == OTTO
        assert body["organization"] == {"id": duo.org.id, "name": "Acme"}
        assert body["role"] == {
            "id": duo.org.roles["guest"],
            "key": "guest",
            "name": "Guest",
        }
        assert body["invited_by"] == {
            "username": "olga",
            "display_name": "Olga Owner",
        }
        assert body["expires_at"] is not None

    def test_no_sign_in_is_needed_and_a_bad_bearer_token_does_not_matter(
        self, client: TestClient, duo: Duo, invite: InviteFunction
    ) -> None:
        invited = invite(duo.org, duo.owner, OTTO)

        r = client.post(
            f"{INVITATIONS}/lookup",
            json={"token": invited.token},
            headers={"Authorization": "Bearer garbage"},
        )

        assert r.status_code == 200, r.text

    def test_the_inviter_is_null_when_the_account_is_gone(
        self, client: TestClient, db: Db, duo: Duo
    ) -> None:
        token = secrets.token_urlsafe(32)
        insert_invitation(
            db, duo.org.id, OTTO, duo.org.roles["member"], None, token=token
        )

        r = _lookup(client, token)

        assert r.status_code == 200, r.text
        assert r.json()["invited_by"] is None

    def test_it_changes_nothing(
        self, client: TestClient, db: Db, duo: Duo, invite: InviteFunction
    ) -> None:
        invited = invite(duo.org, duo.owner, OTTO)
        audit_rows = db.scalar("SELECT count(*) FROM audit_events")

        for _ in range(3):
            assert _lookup(client, invited.token).status_code == 200

        row = db.one(
            "SELECT ended_at, end_reason, accepted_user_id FROM invitations "
            "WHERE id = CAST(:i AS uuid)",
            i=invited.id,
        )
        assert (row["ended_at"], row["end_reason"], row["accepted_user_id"]) == (
            None,
            None,
            None,
        )
        assert db.scalar("SELECT count(*) FROM audit_events") == audit_rows
        assert db.scalar("SELECT count(*) FROM memberships") == 1

    def test_the_answer_is_not_cached(
        self, client: TestClient, duo: Duo, invite: InviteFunction
    ) -> None:
        invited = invite(duo.org, duo.owner, OTTO)

        r = _lookup(client, invited.token)

        assert "no-store" in r.headers["cache-control"]


class TestRefusals:
    @pytest.mark.parametrize(
        ("kwargs", "code"),
        [
            ({"ended": "-1 hour", "reason": "revoked"}, "invitation_invalid"),
            ({"ended": "-1 hour", "reason": "superseded"}, "invitation_invalid"),
            ({"expires": "-1 hour"}, "invitation_expired"),
            ({"ended": "-1 hour", "reason": "accepted"}, "invitation_used"),
            ({"ended": "-1 hour", "reason": "declined"}, "invitation_used"),
            (
                {"expires": "-1 hour", "ended": "-2 hours", "reason": "revoked"},
                "invitation_invalid",
            ),
            (
                {"expires": "-1 hour", "ended": "-2 hours", "reason": "accepted"},
                "invitation_used",
            ),
        ],
        ids=[
            "revoked",
            "superseded",
            "expired",
            "accepted",
            "declined",
            "revoked-and-expired",
            "accepted-and-expired",
        ],
    )
    def test_a_link_that_cannot_be_used_says_why(
        self,
        client: TestClient,
        db: Db,
        duo: Duo,
        kwargs: dict[str, str],
        code: str,
    ) -> None:
        token = secrets.token_urlsafe(32)
        insert_invitation(
            db,
            duo.org.id,
            OTTO,
            duo.org.roles["member"],
            duo.owner.id,
            token=token,
            accepted_user_id=duo.outsider.id
            if kwargs.get("reason") == "accepted"
            else None,
            **kwargs,
        )

        assert_problem(_lookup(client, token), 400, code)

    def test_an_unknown_token_is_invitation_invalid(self, client: TestClient) -> None:
        assert_problem(
            _lookup(client, secrets.token_urlsafe(32)), 400, "invitation_invalid"
        )

    def test_an_unknown_and_a_revoked_link_are_answered_alike(
        self, client: TestClient, db: Db, duo: Duo
    ) -> None:
        """The answer does not tell a link that never existed from a revoked one."""
        token = secrets.token_urlsafe(32)
        insert_invitation(
            db,
            duo.org.id,
            OTTO,
            duo.org.roles["member"],
            duo.owner.id,
            token=token,
            ended="-1 hour",
            reason="revoked",
        )

        revoked = _lookup(client, token)
        unknown = _lookup(client, secrets.token_urlsafe(32))

        assert revoked.status_code == unknown.status_code == 400
        assert _without_request_id(revoked) == _without_request_id(unknown)

    def test_a_token_is_matched_exactly(
        self, client: TestClient, duo: Duo, invite: InviteFunction
    ) -> None:
        invited = invite(duo.org, duo.owner, OTTO)

        for variant in (invited.token.upper(), invited.token[:-1], invited.token + "x"):
            if variant != invited.token:
                assert_problem(_lookup(client, variant), 400, "invitation_invalid")

    def test_the_stored_hash_is_not_a_token(
        self, client: TestClient, db: Db, duo: Duo, invite: InviteFunction
    ) -> None:
        """Only the SHA-256 of the token is stored; the stored value opens nothing."""
        invited = invite(duo.org, duo.owner, OTTO)
        stored = str(
            db.scalar(
                "SELECT token_hash FROM invitations WHERE id = CAST(:i AS uuid)",
                i=invited.id,
            )
        )

        assert stored != invited.token
        assert_problem(_lookup(client, stored), 400, "invitation_invalid")

    @pytest.mark.parametrize(
        "body",
        [{}, {"token": ""}, {"token": "t" * 257}, {"token": 7}, {"token": None}],
        ids=["empty-body", "empty-token", "oversized", "number", "null"],
    )
    def test_a_missing_or_malformed_token_is_a_422(
        self, client: TestClient, body: dict[str, object]
    ) -> None:
        assert_problem(
            client.post(f"{INVITATIONS}/lookup", json=body), 422, "validation_error"
        )

    def test_an_unknown_field_is_a_422(self, client: TestClient) -> None:
        r = client.post(f"{INVITATIONS}/lookup", json={"token": "t", "email": "a@b.de"})

        assert_problem(r, 422, "validation_error")

    def test_the_token_is_not_read_from_the_query(
        self, client: TestClient, duo: Duo, invite: InviteFunction
    ) -> None:
        """It travels in the body so it stays out of logs and referrers."""
        invited = invite(duo.org, duo.owner, OTTO)

        r = client.post(f"{INVITATIONS}/lookup", params={"token": invited.token})

        assert_problem(r, 422, "validation_error")

    def test_a_refusal_is_logged_with_the_reason_and_without_the_token_or_address(
        self, client: TestClient, db: Db, duo: Duo, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.INFO)
        token = secrets.token_urlsafe(32)
        insert_invitation(
            db,
            duo.org.id,
            OTTO,
            duo.org.roles["member"],
            duo.owner.id,
            token=token,
            expires="-1 hour",
        )

        _lookup(client, token)
        _lookup(client, secrets.token_urlsafe(32))

        events = log_events(caplog, "organizations.invitation_refused")
        assert [(e["reason"], e["path"]) for e in events] == [
            ("expired", "lookup"),
            ("invalid", "lookup"),
        ]
        text = log_text(caplog)
        assert token not in text
        assert OTTO not in text

    def test_a_refusal_writes_no_audit_event(self, client: TestClient, db: Db) -> None:
        _lookup(client, secrets.token_urlsafe(32))

        assert (
            db.scalar(
                "SELECT count(*) FROM audit_events "
                "WHERE event_type LIKE 'organizations.invitation%'"
            )
            == 0
        )


class TestRateLimits:
    def test_a_client_address_may_look_up_30_links_a_minute(
        self, client: TestClient
    ) -> None:
        statuses = {
            _lookup(client, secrets.token_urlsafe(32)).status_code for _ in range(30)
        }

        r = _lookup(client, secrets.token_urlsafe(32))

        assert statuses == {400}
        assert_rate_limited(r, window=60)

    def test_one_token_may_be_looked_up_10_times_a_minute(
        self, client: TestClient, duo: Duo, invite: InviteFunction
    ) -> None:
        invited = invite(duo.org, duo.owner, OTTO)
        statuses = {_lookup(client, invited.token).status_code for _ in range(10)}

        r = _lookup(client, invited.token)

        assert statuses == {200}
        assert_rate_limited(r, window=60)

    def test_the_limit_of_one_token_does_not_stop_another(
        self, client: TestClient, duo: Duo, invite: InviteFunction
    ) -> None:
        first = invite(duo.org, duo.owner, OTTO)
        second = invite(duo.org, duo.owner, "other@example.com")
        for _ in range(11):
            _lookup(client, first.token)

        assert _lookup(client, second.token).status_code == 200
