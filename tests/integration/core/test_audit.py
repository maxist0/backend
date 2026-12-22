"""The audit trail on real Postgres: writing, sealing, verifying, retention, rights.

Past days come from `audit_seal_at(limit, day)`, which only the owner (the
`db` helper) may call; the app role seals through `audit_seal(limit)` for
the current UTC day. Tampering is done as the owner, like an attacker with
database access would.
"""

import logging
import uuid
from collections.abc import Iterator
from datetime import UTC, date, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.exc import DBAPIError, ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession

from app import cli
from app.core import (
    ActorType,
    AuditReason,
    ReasonCategory,
    forget_audit_subject,
    get_settings,
    record_audit,
    utcnow,
)
from app.core.audit import (
    GENESIS_HASH,
    ChainProblem,
    prune_chains,
    purge_pii,
    seal_pending,
    seal_round,
    verify_chains,
)
from tests.helpers import (
    Db,
    app_of,
    call_in_app,
    db_clock,
    log_events,
    login,
    register_ok,
    user_id_of,
)

DAY_1 = date(2020, 3, 1)
DAY_2 = DAY_1 + timedelta(days=1)
DAY_3 = DAY_1 + timedelta(days=2)


@pytest.fixture
def app_rw() -> Iterator[Engine]:
    """A sync engine with the application's role."""
    engine = create_engine(get_settings().database_url())
    yield engine
    engine.dispose()


def _insert_events(db: Db, count: int, event_type: str = "probe.happened") -> None:
    for i in range(count):
        db.execute(
            "INSERT INTO audit_events (id, actor_type, event_type, details) "
            "VALUES (:id, 'system', :t, jsonb_build_object('n', :n))",
            id=uuid.uuid7(),
            t=event_type,
            n=i,
        )


def _seal_at(db: Db, day: date, limit: int = 1000) -> None:
    db.execute("SELECT * FROM audit_seal_at(:limit, :day)", limit=limit, day=day)


def _verify(db: Db, first: date, last: date) -> list[tuple[date, int | None, str]]:
    return [
        (row["bad_chain"], row["bad_seq"], row["problem"])
        for row in db.rows(
            "SELECT * FROM audit_verify(CAST(:f AS date), CAST(:l AS date))",
            f=first,
            l=last,
        )
    ]


def _history(db: Db) -> None:
    """Day 1 with three events, day 2 without, day 3 with two (open)."""
    _insert_events(db, 3)
    _seal_at(db, DAY_1)
    _insert_events(db, 2)
    _seal_at(db, DAY_3)


class TestSealing:
    def test_rows_are_chained_in_order_from_the_genesis(self, db: Db) -> None:
        _insert_events(db, 3)

        _seal_at(db, DAY_1)

        rows = db.rows(
            "SELECT chain, seq, prev_hash, row_hash, sealed_at FROM audit_events "
            "ORDER BY id"
        )
        assert [(r["chain"], r["seq"]) for r in rows] == [
            (DAY_1, 1),
            (DAY_1, 2),
            (DAY_1, 3),
        ]
        assert rows[0]["prev_hash"] == GENESIS_HASH
        assert rows[1]["prev_hash"] == rows[0]["row_hash"]
        assert rows[2]["prev_hash"] == rows[1]["row_hash"]
        assert all(r["sealed_at"] is not None for r in rows)
        assert _verify(db, DAY_1, DAY_1) == []

    def test_a_new_day_closes_the_old_ones_and_links_to_their_head(
        self, db: Db
    ) -> None:
        _history(db)

        checkpoints = db.rows(
            "SELECT chain, last_seq, head_hash FROM audit_checkpoints ORDER BY chain"
        )
        day_1_head = db.scalar(
            "SELECT row_hash FROM audit_events WHERE chain = :d AND seq = 3", d=DAY_1
        )
        assert [(c["chain"], c["last_seq"]) for c in checkpoints] == [
            (DAY_1, 3),
            (DAY_2, 0),
        ]
        # An empty day carries the head on.
        assert [c["head_hash"] for c in checkpoints] == [day_1_head, day_1_head]
        assert (
            db.scalar(
                "SELECT prev_hash FROM audit_events WHERE chain = :d AND seq = 1",
                d=DAY_3,
            )
            == day_1_head
        )
        assert _verify(db, DAY_1, DAY_3) == []

    def test_the_hash_does_not_depend_on_the_session_time_zone(self, db: Db) -> None:
        _insert_events(db, 1)
        _seal_at(db, DAY_1)

        recomputed = db.scalar(
            "SELECT audit_row_hash(e.prev_hash, e) = e.row_hash "
            "FROM audit_events e, (SELECT set_config('TimeZone', 'Pacific/Kiritimati', "
            "false)) AS tz"
        )

        assert recomputed is True

    def test_an_uncommitted_event_is_sealed_after_its_commit(
        self, db: Db, app_rw: Engine
    ) -> None:
        """No lock in the request: the sealer skips what it cannot see yet."""
        _insert_events(db, 1)
        late_id = uuid.uuid7()
        with app_rw.connect() as writer:
            writer.execute(
                text(
                    "INSERT INTO audit_events (id, actor_type, event_type) "
                    "VALUES (:id, 'system', 'probe.late')"
                ),
                {"id": late_id},
            )
            _seal_at(db, DAY_1)
            assert db.scalar("SELECT count(*) FROM audit_events WHERE seq IS NULL") == 0
            writer.commit()

        _seal_at(db, DAY_1)

        assert db.scalar("SELECT seq FROM audit_events WHERE id = :i", i=late_id) == 2
        assert _verify(db, DAY_1, DAY_1) == []

    def test_a_second_sealer_seals_nothing_while_the_first_runs(
        self, db: Db, app_rw: Engine
    ) -> None:
        _insert_events(db, 2)
        with app_rw.connect() as holder:
            holder.execute(text("SELECT pg_advisory_lock(x'6175646974736561'::bigint)"))
            with app_rw.connect() as second:
                sealed = second.execute(text("SELECT * FROM audit_seal(10)")).one()
                second.commit()
            holder.execute(text("SELECT pg_advisory_unlock_all()"))

        assert sealed.sealed_count == 0
        assert db.scalar("SELECT count(*) FROM audit_events WHERE seq IS NULL") == 2


class TestVerify:
    def test_a_changed_row_names_its_chain_and_place(self, db: Db) -> None:
        _history(db)

        db.execute(
            "UPDATE audit_events SET details = '{\"n\": 99}' "
            "WHERE chain = :d AND seq = 2",
            d=DAY_1,
        )

        assert _verify(db, DAY_1, DAY_3) == [(DAY_1, 2, "hash_mismatch")]

    def test_a_row_deleted_in_the_middle_breaks_the_chain(self, db: Db) -> None:
        _history(db)

        db.execute("DELETE FROM audit_events WHERE chain = :d AND seq = 2", d=DAY_1)

        assert _verify(db, DAY_1, DAY_3) == [
            (DAY_1, 2, "missing_rows"),
            (DAY_1, 3, "prev_hash_mismatch"),
        ]

    def test_a_row_deleted_at_the_end_of_a_closed_day_misses_its_checkpoint(
        self, db: Db
    ) -> None:
        _history(db)

        db.execute("DELETE FROM audit_events WHERE chain = :d AND seq = 3", d=DAY_1)

        assert _verify(db, DAY_1, DAY_3) == [(DAY_1, 3, "checkpoint_mismatch")]

    def test_a_deleted_day_is_found(self, db: Db) -> None:
        _history(db)

        db.execute("DELETE FROM audit_events WHERE chain = :d", d=DAY_1)

        assert _verify(db, DAY_1, DAY_3) == [(DAY_1, 3, "checkpoint_mismatch")]

    def test_a_deleted_checkpoint_is_found(self, db: Db) -> None:
        _history(db)

        db.execute("DELETE FROM audit_checkpoints WHERE chain = :d", d=DAY_1)

        assert _verify(db, DAY_1, DAY_3) == [(DAY_1, None, "checkpoint_missing")]

    def test_the_cli_reports_a_broken_chain_with_exit_code_1(
        self, db: Db, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _history(db)
        args = [
            "audit",
            "verify",
            "--from",
            DAY_1.isoformat(),
            "--to",
            DAY_3.isoformat(),
        ]

        assert cli.main(args) == 0
        assert "OK audit chains 2020-03-01 to 2020-03-03" in capsys.readouterr().out

        db.execute("UPDATE audit_events SET event_type = 'probe.forged' WHERE seq = 1")

        assert cli.main(args) == 1
        out = capsys.readouterr().out
        assert "BROKEN chain=2020-03-01 seq=1 problem=hash_mismatch" in out
        assert "BROKEN chain=2020-03-03 seq=1 problem=hash_mismatch" in out


class TestRetention:
    def test_prune_deletes_old_closed_chains_and_keeps_their_checkpoints(
        self, client: TestClient, db: Db
    ) -> None:
        _history(db)
        _insert_events(db, 1)  # unsealed: never pruned

        async def _prune() -> int:
            async with app_of(client).state.session_factory() as session:
                return await prune_chains(session, 365)

        deleted = call_in_app(client, _prune)

        assert deleted == 3  # day 1; day 3 is still open
        assert (
            db.scalar("SELECT count(*) FROM audit_events WHERE chain = :d", d=DAY_1)
            == 0
        )
        assert db.scalar("SELECT count(*) FROM audit_checkpoints") == 2
        assert _verify(db, DAY_2, DAY_3) == []

    def test_prune_refuses_less_than_365_days(self, app_rw: Engine) -> None:
        with app_rw.connect() as conn, pytest.raises(DBAPIError, match="at least 365"):
            conn.execute(text("SELECT audit_prune(364)"))

    @pytest.mark.usefixtures("captured_emails")
    def test_purge_deletes_only_old_client_data(
        self, client: TestClient, db: Db
    ) -> None:
        register_ok(client, username="alice")
        db.execute(
            "UPDATE audit_events SET occurred_at = now() - interval '91 days' "
            "WHERE event_type = 'auth.register'"
        )

        async def _purge() -> int:
            async with app_of(client).state.session_factory() as session:
                return await purge_pii(session, 90)

        assert call_in_app(client, _purge) == 1
        assert (
            db.scalar(
                "SELECT count(*) FROM audit_event_pii p JOIN audit_events e "
                "ON e.id = p.event_id WHERE e.event_type = 'auth.register'"
            )
            == 0
        )
        assert db.scalar("SELECT count(*) FROM audit_event_pii") == 1


class TestPseudonyms:
    @pytest.mark.usefixtures("captured_emails")
    def test_a_request_stores_the_pseudonym_request_id_and_client_data(
        self, client: TestClient, db: Db
    ) -> None:
        register_ok(client, username="alice")

        r = login(client, username="alice", headers={"X-Request-ID": "req-audit-1"})

        assert r.status_code == 200
        row = db.one(
            "SELECT e.actor_pseudonym::text AS actor, e.target_type, e.target_ref, "
            "e.request_id, p.ip_address, s.user_id::text AS user_id "
            "FROM audit_events e JOIN audit_event_pii p ON p.event_id = e.id "
            "JOIN audit_subjects s ON s.pseudonym = e.actor_pseudonym "
            "WHERE e.event_type = 'auth.login_success'"
        )
        assert row["actor"] == row["target_ref"]
        assert row["target_type"] == "user"
        assert row["user_id"] == user_id_of(db, "alice")
        assert row["actor"] != row["user_id"]
        assert row["request_id"] == "req-audit-1"
        assert row["ip_address"] == "testclient"
        assert db.scalar("SELECT count(*) FROM audit_subjects") == 1

    @pytest.mark.usefixtures("captured_emails")
    def test_forgetting_a_user_keeps_every_chain_valid(
        self, client: TestClient, db: Db
    ) -> None:
        register_ok(client, username="alice")
        login(client, username="alice", password="WrongPass!1")  # anonymous actor
        login(client, username="alice")
        user_id = uuid.UUID(user_id_of(db, "alice"))
        _seal_at(db, DAY_1)

        async def _forget() -> bool:
            async with app_of(client).state.session_factory() as session:
                forgotten = await forget_audit_subject(session, user_id)
                await session.commit()
                return forgotten

        assert call_in_app(client, _forget) is True
        assert db.scalar("SELECT count(*) FROM audit_subjects") == 0
        # Only the failed login's client data stays: it is the stranger's.
        assert db.scalar("SELECT count(*) FROM audit_event_pii") == 1
        assert _verify(db, DAY_1, DAY_1) == []
        assert call_in_app(client, _forget) is False

    def test_a_user_actor_needs_a_user(self, client: TestClient) -> None:
        async def _record() -> None:
            async with app_of(client).state.session_factory() as session:
                await record_audit(session, "probe.happened", actor_type=ActorType.USER)

        with pytest.raises(ValueError, match="actor_user_id"):
            call_in_app(client, _record)

    @pytest.mark.parametrize("event_type", ["happened", "Probe.x", "probe."])
    def test_a_malformed_event_type_is_refused(
        self, client: TestClient, event_type: str
    ) -> None:
        async def _record() -> None:
            async with app_of(client).state.session_factory() as session:
                await record_audit(session, event_type, actor_type=ActorType.SYSTEM)

        with pytest.raises(ValueError, match="malformed"):
            call_in_app(client, _record)


def _record_with_reason(
    client: TestClient,
    reason: AuditReason,
    *,
    actor_user_id: uuid.UUID | None = None,
    details: dict[str, str] | None = None,
) -> None:
    async def _record() -> None:
        async with app_of(client).state.session_factory() as session:
            await record_audit(
                session,
                "probe.happened",
                actor_type=ActorType.ADMIN,
                actor_user_id=actor_user_id,
                details=details,
                reason=reason,
            )
            await session.commit()

    call_in_app(client, _record)


def _reason_row(db: Db) -> dict[str, object]:
    return dict(
        db.one(
            "SELECT e.details, p.reason, p.ip_address FROM audit_events e "
            "LEFT JOIN audit_event_pii p ON p.event_id = e.id "
            "WHERE e.event_type = 'probe.happened'"
        )
    )


class TestReasons:
    """The category is hashed in `details`; the text is client data."""

    def test_the_category_goes_into_details_and_the_text_into_the_pii_row(
        self, client: TestClient, db: Db
    ) -> None:
        text = "  ticket 42 from Carla Nordmann  "

        _record_with_reason(
            client,
            AuditReason(ReasonCategory.INCIDENT, text),
            details={"flag": "notes.pinning"},
        )

        row = _reason_row(db)
        assert row["details"] == {
            "flag": "notes.pinning",
            "reason_category": "incident",
        }
        assert row["reason"] == "ticket 42 from Carla Nordmann"
        assert row["ip_address"] is None
        assert (
            db.scalar(
                "SELECT count(*) FROM audit_events WHERE details::text LIKE '%Carla%'"
            )
            == 0
        )

    def test_a_long_text_is_cut_to_the_column(self, client: TestClient, db: Db) -> None:
        _record_with_reason(client, AuditReason(ReasonCategory.OTHER, "x" * 600))

        assert _reason_row(db)["reason"] == "x" * 500

    @pytest.mark.parametrize("text", [None, "   "])
    def test_a_category_without_text_writes_no_client_data(
        self, client: TestClient, db: Db, text: str | None
    ) -> None:
        _record_with_reason(client, AuditReason(ReasonCategory.MAINTENANCE, text))

        assert _reason_row(db)["details"] == {"reason_category": "maintenance"}
        assert db.scalar("SELECT count(*) FROM audit_event_pii") == 0

    def test_details_must_not_hold_the_category_key(self, client: TestClient) -> None:
        with pytest.raises(ValueError, match="reason_category"):
            _record_with_reason(
                client,
                AuditReason(ReasonCategory.OTHER, "why"),
                details={"reason_category": "forged"},
            )

    def test_the_purge_deletes_the_text_with_the_client_data(
        self, client: TestClient, db: Db
    ) -> None:
        _record_with_reason(client, AuditReason(ReasonCategory.ROLLOUT, "for Carla"))
        db.execute(
            "UPDATE audit_events SET occurred_at = now() - interval '91 days' "
            "WHERE event_type = 'probe.happened'"
        )

        async def _purge() -> int:
            async with app_of(client).state.session_factory() as session:
                return await purge_pii(session, 90)

        assert call_in_app(client, _purge) == 1
        row = _reason_row(db)
        assert row["reason"] is None
        assert row["details"] == {"reason_category": "rollout"}

    @pytest.mark.usefixtures("captured_emails")
    def test_forgetting_the_admin_deletes_the_text(
        self, client: TestClient, db: Db
    ) -> None:
        register_ok(client, username="alice")
        admin_id = uuid.UUID(user_id_of(db, "alice"))
        _record_with_reason(
            client,
            AuditReason(ReasonCategory.DEBUGGING, "for Carla"),
            actor_user_id=admin_id,
        )

        async def _forget() -> bool:
            async with app_of(client).state.session_factory() as session:
                forgotten = await forget_audit_subject(session, admin_id)
                await session.commit()
                return forgotten

        assert call_in_app(client, _forget) is True
        assert _reason_row(db)["reason"] is None


class TestApplicationRole:
    """`app_rw` inserts events but can change no audit row."""

    @pytest.mark.parametrize(
        "statement",
        [
            "UPDATE audit_events SET details = '{}'",
            "DELETE FROM audit_events",
            "UPDATE audit_event_pii SET ip_address = '1.2.3.4'",
            "DELETE FROM audit_event_pii",
            "UPDATE audit_subjects SET user_id = gen_random_uuid()",
            "DELETE FROM audit_subjects",
            (
                "INSERT INTO audit_checkpoints (chain, last_seq, head_hash) "
                "VALUES ('2020-01-01', 0, 'x')"
            ),
            "DELETE FROM audit_checkpoints",
            (
                "INSERT INTO audit_events (id, actor_type, event_type, chain, seq, "
                "prev_hash, row_hash, sealed_at) VALUES (gen_random_uuid(), 'system', "
                "'probe.forged', '2020-01-01', 1, 'x', 'x', now())"
            ),
            (
                "INSERT INTO audit_events (id, actor_type, event_type, occurred_at) "
                "VALUES (gen_random_uuid(), 'system', 'probe.backdated', '2020-01-01')"
            ),
            "SELECT * FROM audit_seal_at(10, '2020-01-01')",
        ],
    )
    def test_is_denied(self, db: Db, app_rw: Engine, statement: str) -> None:
        _insert_events(db, 1)
        _seal_at(db, DAY_1)
        db.execute(
            "INSERT INTO audit_subjects (pseudonym, user_id) "
            "VALUES (gen_random_uuid(), gen_random_uuid())"
        )
        db.execute(
            "INSERT INTO audit_event_pii (event_id, ip_address) "
            "SELECT id, '10.0.0.1' FROM audit_events"
        )

        with app_rw.connect() as conn, pytest.raises(ProgrammingError) as excinfo:
            conn.execute(text(statement))

        assert "permission denied" in str(excinfo.value)

    def test_may_insert_an_event_and_seal(self, app_rw: Engine, db: Db) -> None:
        with app_rw.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO audit_events (id, actor_type, event_type) "
                    "VALUES (gen_random_uuid(), 'system', 'probe.happened')"
                )
            )
            sealed = conn.execute(text("SELECT * FROM audit_seal(10)")).one()

        assert sealed.sealed_count == 1
        assert sealed.open_chain == utcnow().date()
        assert _verify(db, sealed.open_chain, sealed.open_chain) == []


async def _seal_pending(client: TestClient) -> tuple[date, ...]:
    """Run the sealer in the app; the days it closed."""
    report = await seal_pending(app_of(client).state.session_factory, batch_size=10)
    return report.closed


class TestSealer:
    @pytest.mark.usefixtures("captured_emails")
    def test_seal_pending_chains_everything_and_logs_the_head(
        self, client: TestClient, db: Db, caplog: pytest.LogCaptureFixture
    ) -> None:
        register_ok(client, username="alice")
        caplog.set_level(logging.INFO)

        async def _seal() -> int:
            factory = app_of(client).state.session_factory
            report = await seal_pending(factory, batch_size=1)
            return report.sealed

        assert call_in_app(client, _seal) == 2
        events = log_events(caplog, "audit.sealed")
        head = db.scalar("SELECT row_hash FROM audit_events WHERE seq = 2")
        assert [e["last_seq"] for e in events] == [1, 2]
        assert events[-1]["head_hash"] == head

    @pytest.mark.parametrize("state", ["intact", "tampered"])
    def test_seal_pending_records_the_verification_of_each_closed_day(
        self, client: TestClient, db: Db, state: str
    ) -> None:
        tampered = state == "tampered"
        yesterday = db_clock(db).astimezone(UTC).date() - timedelta(days=1)
        _insert_events(db, 3)
        _seal_at(db, yesterday)
        if tampered:
            db.execute("UPDATE audit_events SET details = '{}' WHERE seq = 2")

        async def _seal() -> tuple[date, ...]:
            factory = app_of(client).state.session_factory
            report = await seal_pending(factory, batch_size=10)
            return report.closed

        closed = call_in_app(client, _seal)

        rows = db.rows(
            "SELECT actor_type, actor_pseudonym, details FROM audit_events "
            "WHERE event_type = 'core.chain_verified'"
        )
        day = yesterday.isoformat()
        assert closed == (yesterday,)
        assert [(r["actor_type"], r["actor_pseudonym"]) for r in rows] == [
            ("system", None)
        ]
        assert rows[0]["details"] == {
            "first": day,
            "last": day,
            "problems": 1 if tampered else 0,
            "first_problem": f"{day}#2 hash_mismatch" if tampered else None,
            "problem_days": f"{day}:1" if tampered else "",
        }

    def test_seal_pending_records_each_closed_day_before_its_verification(
        self, client: TestClient, db: Db
    ) -> None:
        yesterday = db_clock(db).astimezone(UTC).date() - timedelta(days=1)
        _insert_events(db, 3)
        _seal_at(db, yesterday)
        head = db.scalar(
            "SELECT row_hash FROM audit_events WHERE chain = :d AND seq = 3",
            d=yesterday,
        )

        call_in_app(client, lambda: _seal_pending(client))

        rows = db.rows(
            "SELECT event_type, actor_type, actor_pseudonym, details FROM audit_events "
            "WHERE event_type IN ('core.chain_sealed', 'core.chain_verified') "
            "ORDER BY id"
        )
        assert [r["event_type"] for r in rows] == [
            "core.chain_sealed",
            "core.chain_verified",
        ]
        assert (rows[0]["actor_type"], rows[0]["actor_pseudonym"]) == ("system", None)
        assert rows[0]["details"] == {
            "chain": yesterday.isoformat(),
            "last_seq": 3,
            "head_hash": head,
            "events": 3,
        }

    def test_the_seal_event_is_chained_into_the_next_day(
        self, client: TestClient, db: Db
    ) -> None:
        """The closed day's head becomes part of the following day's chain."""
        today = db_clock(db).astimezone(UTC).date()
        yesterday = today - timedelta(days=1)
        _insert_events(db, 2)
        _seal_at(db, yesterday)

        call_in_app(client, lambda: _seal_pending(client))
        call_in_app(client, lambda: _seal_pending(client))

        sealed = db.one(
            "SELECT chain, seq FROM audit_events WHERE event_type = 'core.chain_sealed'"
        )
        assert sealed["chain"] == today
        assert sealed["seq"] is not None
        assert _verify(db, yesterday, today) == []

    def test_a_day_closed_again_gets_no_second_seal_event(
        self, client: TestClient, db: Db
    ) -> None:
        yesterday = db_clock(db).astimezone(UTC).date() - timedelta(days=1)
        _insert_events(db, 2)
        _seal_at(db, yesterday)
        assert call_in_app(client, lambda: _seal_pending(client)) == (yesterday,)
        # The closing step runs once more for the same day.
        db.execute("DELETE FROM audit_checkpoints WHERE chain = :d", d=yesterday)

        assert call_in_app(client, lambda: _seal_pending(client)) == (yesterday,)

        count = "SELECT count(*) FROM audit_events WHERE event_type = :t"
        assert db.scalar(count, t="core.chain_sealed") == 1
        assert db.scalar(count, t="core.chain_verified") == 2

    def test_a_day_without_events_is_sealed_with_the_previous_head(
        self, client: TestClient, db: Db
    ) -> None:
        today = db_clock(db).astimezone(UTC).date()
        two_days_ago = today - timedelta(days=2)
        _insert_events(db, 1)
        _seal_at(db, two_days_ago)
        head = db.scalar(
            "SELECT row_hash FROM audit_events WHERE chain = :d", d=two_days_ago
        )

        call_in_app(client, lambda: _seal_pending(client))

        details = [
            row["details"]
            for row in db.rows(
                "SELECT details FROM audit_events "
                "WHERE event_type = 'core.chain_sealed' ORDER BY id"
            )
        ]
        assert details == [
            {
                "chain": two_days_ago.isoformat(),
                "last_seq": 1,
                "head_hash": head,
                "events": 1,
            },
            {
                "chain": (two_days_ago + timedelta(days=1)).isoformat(),
                "last_seq": 0,
                "head_hash": head,
                "events": 0,
            },
        ]

    def test_verify_through_the_session(self, client: TestClient, db: Db) -> None:
        _history(db)
        db.execute("UPDATE audit_events SET details = '{}' WHERE seq = 1")

        async def _verify_async() -> list[ChainProblem]:
            session: AsyncSession
            async with app_of(client).state.session_factory() as session:
                return await verify_chains(session, DAY_1, DAY_3)

        problems = call_in_app(client, _verify_async)

        assert [(p.chain, p.seq, p.problem) for p in problems] == [
            (DAY_1, 1, "hash_mismatch"),
            (DAY_3, 1, "hash_mismatch"),
        ]

    def test_seal_round_reports_the_open_chain(
        self, client: TestClient, db: Db
    ) -> None:
        _insert_events(db, 2)

        async def _round() -> tuple[int, int, str | None]:
            async with app_of(client).state.session_factory() as session:
                result = await seal_round(session, limit=10)
            return result.sealed, result.last_seq, result.head_hash

        sealed, last_seq, head = call_in_app(client, _round)

        assert (sealed, last_seq) == (2, 2)
        assert head == db.scalar("SELECT row_hash FROM audit_events WHERE seq = 2")
