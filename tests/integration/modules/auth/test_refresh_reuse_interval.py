"""The previous refresh token, once, within the reuse interval.

A refresh whose answer was lost leaves the client with the token the server
just rotated. Within `REFRESH_TOKEN_REUSE_INTERVAL_SECONDS` of the rotation,
and while its successor is unused, that token gets a new pair once instead
of the family's revocation; the successor is revoked as `superseded`.
Everything else stays reuse and revokes the family. The interval is judged
on the database clock, so tests age a rotation with SQL.
"""

import pytest
from fastapi.testclient import TestClient

from app.core import get_settings
from tests.helpers import (
    CapturedEmails,
    Db,
    Tokens,
    audit_count,
    bearer,
    log_events,
    login_tokens,
    refresh_with,
    register_ok,
    run_parallel,
)


@pytest.fixture
def alice(client: TestClient, captured_emails: CapturedEmails) -> Tokens:
    register_ok(client, username="alice")
    assert captured_emails.of_kind("verify")
    return login_tokens(client, "alice")


def _live_sessions(db: Db) -> int:
    return int(db.scalar("SELECT count(*) FROM sessions WHERE NOT is_revoked"))


def _assert_family_revoked(db: Db) -> None:
    assert _live_sessions(db) == 0
    assert db.scalar(
        "SELECT count(*) FROM sessions WHERE revoke_reason = 'reuse_detected'"
    )


class TestTolerated:
    def test_the_previous_token_gets_a_new_pair_in_the_same_family(
        self,
        client: TestClient,
        db: Db,
        alice: Tokens,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        _, lost = refresh_with(client, alice.refresh)
        assert lost is not None

        r, again = refresh_with(client, alice.refresh)

        assert r.status_code == 200, r.text
        assert again is not None
        assert (
            client.get("/api/v1/users/me", headers=bearer(again.access)).status_code
            == 200
        )
        assert db.scalar("SELECT count(DISTINCT family_id) FROM sessions") == 1
        assert _live_sessions(db) == 1
        reasons = db.rows("SELECT revoke_reason FROM sessions ORDER BY created_at")
        assert [row["revoke_reason"] for row in reasons] == [
            "rotated",
            "superseded",
            None,
        ]
        assert audit_count(db, "auth.refresh_reuse_tolerated", "alice") == 1
        assert audit_count(db, "auth.session_revoked", "alice") == 0
        assert len(log_events(caplog, "auth.refresh_reuse_tolerated")) == 1
        # The new pair rotates normally.
        assert refresh_with(client, again.refresh)[0].status_code == 200

    def test_the_superseded_rows_point_at_their_successors(
        self, client: TestClient, db: Db, alice: Tokens
    ) -> None:
        refresh_with(client, alice.refresh)
        refresh_with(client, alice.refresh)

        rows = db.rows(
            "SELECT id, revoke_reason, replaced_by_id FROM sessions ORDER BY created_at"
        )
        first, superseded, live = rows
        assert first["revoke_reason"] == "rotated"
        assert first["replaced_by_id"] == superseded["id"]
        assert superseded["replaced_by_id"] == live["id"]
        assert live["replaced_by_id"] is None

    @pytest.mark.usefixtures("without_rate_limits")
    def test_two_parallel_refreshes_of_the_live_token_both_get_a_pair(
        self, client: TestClient, db: Db, alice: Tokens
    ) -> None:
        """Default config: the second is tolerated; the first pair is superseded.

        The frontend serialises refreshes per browser (Web Locks), so only one
        of the two pairs would ever be stored by one browser.
        """
        assert get_settings().REFRESH_TOKEN_REUSE_INTERVAL_SECONDS == 15

        responses = run_parallel(
            2,
            lambda _: client.post(
                "/api/v1/auth/refresh",
                headers={"Cookie": f"refresh_token={alice.refresh}"},
            ),
        )

        assert [r.status_code for r in responses] == [200, 200]
        assert _live_sessions(db) == 1
        assert (
            db.scalar(
                "SELECT count(*) FROM sessions WHERE revoke_reason = 'superseded'"
            )
            == 1
        )
        assert audit_count(db, "auth.refresh_reuse_tolerated", "alice") == 1


class TestStillReuse:
    def test_a_second_use_of_the_previous_token_revokes_the_family(
        self, client: TestClient, db: Db, alice: Tokens
    ) -> None:
        refresh_with(client, alice.refresh)
        assert refresh_with(client, alice.refresh)[0].status_code == 200

        r, _ = refresh_with(client, alice.refresh)

        assert r.status_code == 401
        _assert_family_revoked(db)

    def test_the_superseded_successor_revokes_the_family(
        self, client: TestClient, db: Db, alice: Tokens
    ) -> None:
        """Whoever got the superseded token (a thief who refreshed first) trips it."""
        _, thiefs = refresh_with(client, alice.refresh)
        assert thiefs is not None
        assert refresh_with(client, alice.refresh)[0].status_code == 200

        r, _ = refresh_with(client, thiefs.refresh)

        assert r.status_code == 401
        _assert_family_revoked(db)

    def test_an_older_token_is_never_tolerated(
        self, client: TestClient, db: Db, alice: Tokens
    ) -> None:
        _, second = refresh_with(client, alice.refresh)
        assert second is not None
        assert refresh_with(client, second.refresh)[0].status_code == 200

        r, _ = refresh_with(client, alice.refresh)

        assert r.status_code == 401
        _assert_family_revoked(db)

    def test_after_the_interval_the_previous_token_revokes_the_family(
        self, client: TestClient, db: Db, alice: Tokens
    ) -> None:
        refresh_with(client, alice.refresh)
        db.execute(
            "UPDATE sessions SET revoked_at = revoked_at - interval '1 minute' "
            "WHERE revoke_reason = 'rotated'"
        )

        r, _ = refresh_with(client, alice.refresh)

        assert r.status_code == 401
        _assert_family_revoked(db)

    @pytest.mark.usefixtures("reuse_interval_off")
    def test_with_the_interval_off_every_reuse_revokes(
        self, client: TestClient, db: Db, alice: Tokens
    ) -> None:
        refresh_with(client, alice.refresh)

        r, _ = refresh_with(client, alice.refresh)

        assert r.status_code == 401
        _assert_family_revoked(db)

    def test_a_revoked_family_is_not_revived(
        self, client: TestClient, db: Db, alice: Tokens
    ) -> None:
        _, current = refresh_with(client, alice.refresh)
        assert current is not None
        assert (
            client.post(
                "/api/v1/auth/logout-all", headers=bearer(current.access)
            ).status_code
            == 204
        )

        r, _ = refresh_with(client, alice.refresh)

        assert r.status_code == 401
        assert _live_sessions(db) == 0
        assert audit_count(db, "auth.refresh_reuse_tolerated", "alice") == 0

    def test_logout_with_the_previous_token_stays_reuse(
        self, client: TestClient, db: Db, alice: Tokens
    ) -> None:
        refresh_with(client, alice.refresh)

        r = client.post(
            "/api/v1/auth/logout", headers={"Cookie": f"refresh_token={alice.refresh}"}
        )

        assert r.status_code == 401
        _assert_family_revoked(db)

    @pytest.mark.usefixtures("without_rate_limits")
    def test_parallel_presentations_get_one_pair(
        self, client: TestClient, db: Db, alice: Tokens
    ) -> None:
        refresh_with(client, alice.refresh)

        responses = run_parallel(
            2,
            lambda _: client.post(
                "/api/v1/auth/refresh",
                headers={"Cookie": f"refresh_token={alice.refresh}"},
            ),
        )

        assert sorted(r.status_code for r in responses) == [200, 401]
        _assert_family_revoked(db)
        assert audit_count(db, "auth.refresh_reuse_tolerated", "alice") == 1
