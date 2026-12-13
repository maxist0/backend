"""The daily cleanup of invitations that can no longer be accepted.

An invitation is kept for 30 days after it ended or ran out, then deleted: the
address may belong to someone who never signs up. Open invitations and recent
ones stay. Margins are days, so the database clock's steps do not matter.
"""

import logging

import pytest
from fastapi.testclient import TestClient

from app.modules.organizations import service
from app.modules.organizations.tasks import cleanup_invitations_task
from tests.helpers import (
    INVITATIONS,
    Db,
    app_of,
    assert_problem,
    call_in_app,
    insert_invitation,
    log_events,
    run_task,
)
from tests.integration.modules.organizations.conftest import Duo, InviteFunction


def _ids(db: Db) -> set[str]:
    return {str(row["id"]) for row in db.rows("SELECT id FROM invitations")}


class TestWhatIsDeleted:
    def test_only_invitations_that_ended_or_ran_out_over_30_days_ago_go(
        self, client: TestClient, db: Db, duo: Duo
    ) -> None:
        role = duo.org.roles["member"]
        by = duo.owner.id

        def make(email: str, **kwargs: str) -> str:
            return insert_invitation(db, duo.org.id, email, role, by, **kwargs)

        # Deleted: ended, or expired, more than 30 days ago.
        old_accepted = make(
            "a1@example.com", expires="-24 days", ended="-35 days", reason="accepted"
        )
        old_declined = make(
            "a2@example.com", expires="-24 days", ended="-31 days", reason="declined"
        )
        old_revoked = make(
            "a3@example.com", expires="-24 days", ended="-45 days", reason="revoked"
        )
        old_superseded = make(
            "a4@example.com", expires="-24 days", ended="-31 days", reason="superseded"
        )
        old_expired = make("a5@example.com", expires="-31 days")
        # Kept: recent, or still open.
        recent_ended = make(
            "b1@example.com", expires="-20 days", ended="-29 days", reason="revoked"
        )
        recent_expired = make("b2@example.com", expires="-29 days")
        just_ended = make("b3@example.com", ended="-1 hour", reason="declined")
        just_expired = make("b4@example.com", expires="-1 hour")
        pending = make("b5@example.com", expires="7 days")

        run_task(client, cleanup_invitations_task)

        assert _ids(db) == {
            recent_ended,
            recent_expired,
            just_ended,
            just_expired,
            pending,
        }
        gone = {old_accepted, old_declined, old_revoked, old_superseded, old_expired}
        assert gone.isdisjoint(_ids(db))

    def test_it_leaves_the_memberships_the_invitations_created(
        self, client: TestClient, db: Db, duo: Duo
    ) -> None:
        insert_invitation(
            db,
            duo.org.id,
            "joined@example.com",
            duo.org.roles["member"],
            duo.owner.id,
            expires="-24 days",
            ended="-35 days",
            reason="accepted",
            accepted_user_id=duo.outsider.id,
        )
        memberships = db.scalar("SELECT count(*) FROM memberships")
        assignments = db.scalar("SELECT count(*) FROM org_role_assignments")

        run_task(client, cleanup_invitations_task)

        assert db.scalar("SELECT count(*) FROM invitations") == 0
        assert db.scalar("SELECT count(*) FROM memberships") == memberships
        assert db.scalar("SELECT count(*) FROM org_role_assignments") == assignments

    def test_the_link_of_a_deleted_invitation_is_invalid(
        self, client: TestClient, db: Db, duo: Duo
    ) -> None:
        insert_invitation(
            db,
            duo.org.id,
            "gone@example.com",
            duo.org.roles["member"],
            duo.owner.id,
            token="a-token-of-a-deleted-invitation",
            expires="-24 days",
            ended="-35 days",
            reason="declined",
        )
        before = client.post(
            f"{INVITATIONS}/lookup", json={"token": "a-token-of-a-deleted-invitation"}
        )
        assert_problem(before, 400, "invitation_used")

        run_task(client, cleanup_invitations_task)

        after = client.post(
            f"{INVITATIONS}/lookup", json={"token": "a-token-of-a-deleted-invitation"}
        )
        assert_problem(after, 400, "invitation_invalid")

    def test_a_second_run_deletes_nothing_more(
        self, client: TestClient, db: Db, duo: Duo, invite: InviteFunction
    ) -> None:
        invite(duo.org, duo.owner, "open@example.com")
        insert_invitation(
            db,
            duo.org.id,
            "old@example.com",
            duo.org.roles["member"],
            duo.owner.id,
            expires="-40 days",
        )

        run_task(client, cleanup_invitations_task)
        left = _ids(db)
        run_task(client, cleanup_invitations_task)

        assert len(left) == 1
        assert _ids(db) == left

    def test_the_run_is_logged_with_the_count_and_nothing_personal(
        self,
        client: TestClient,
        db: Db,
        duo: Duo,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        caplog.set_level(logging.INFO)
        for i in range(3):
            insert_invitation(
                db,
                duo.org.id,
                f"old{i}@example.com",
                duo.org.roles["member"],
                duo.owner.id,
                expires="-40 days",
            )

        run_task(client, cleanup_invitations_task)

        [event] = log_events(caplog, "organizations.invitations_cleaned")
        assert (event["deleted"], event["capped"]) == (3, False)
        assert "@example.com" not in str(event)


class TestBatches:
    @staticmethod
    def _old_rows(db: Db, duo: Duo, count: int) -> None:
        for i in range(count):
            insert_invitation(
                db,
                duo.org.id,
                f"old{i}@example.com",
                duo.org.roles["member"],
                duo.owner.id,
                expires="-40 days",
            )

    def test_a_run_deletes_in_batches_until_none_is_left(
        self, client: TestClient, db: Db, duo: Duo
    ) -> None:
        self._old_rows(db, duo, 5)

        async def run() -> tuple[int, bool]:
            async with app_of(client).state.session_factory() as session:
                return await service.cleanup_invitations(
                    session, batch_size=2, max_batches=10
                )

        deleted, capped = call_in_app(client, run)

        assert (deleted, capped) == (5, False)
        assert _ids(db) == set()

    def test_a_run_stops_at_the_batch_cap_and_says_so(
        self, client: TestClient, db: Db, duo: Duo
    ) -> None:
        self._old_rows(db, duo, 5)

        async def run() -> tuple[int, bool]:
            async with app_of(client).state.session_factory() as session:
                return await service.cleanup_invitations(
                    session, batch_size=2, max_batches=2
                )

        deleted, capped = call_in_app(client, run)

        assert (deleted, capped) == (4, True)
        assert len(_ids(db)) == 1

    def test_each_batch_is_committed_on_its_own(
        self, client: TestClient, db: Db, duo: Duo
    ) -> None:
        """A run that stops after one batch has already made that batch permanent."""
        self._old_rows(db, duo, 4)

        async def run() -> tuple[int, bool]:
            async with app_of(client).state.session_factory() as session:
                return await service.cleanup_invitations(
                    session, batch_size=2, max_batches=1
                )

        call_in_app(client, run)

        assert len(_ids(db)) == 2
