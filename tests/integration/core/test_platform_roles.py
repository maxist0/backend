"""Platform roles in the core: resolution, grant, revoke, the check, the table's guards.

Ranges are written as the database owner with `insert_platform_role`, relative to
the database clock (`now() + interval`), so no test sleeps. The calls into the
core run on the app's event loop as the application role, like a request does.
The HTTP side is tested in `tests/integration/modules/permissions/`.
"""

import uuid
from collections.abc import Awaitable, Callable, Collection, Mapping
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from prometheus_client import REGISTRY
from sqlalchemy import Engine, text
from sqlalchemy.exc import IntegrityError, ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import (
    SYSTEM_ACTOR,
    Actor,
    ActorType,
    InvalidValidityRangeError,
    MfaRequiredError,
    PermissionDeniedError,
    PlatformRole,
    PlatformRoleOverlapError,
    check_platform_permission,
    grant_platform_role,
    holds_platform_role,
    lock_open_assignments,
    platform_permissions,
    platform_roles,
    revoke_all_platform_roles,
    revoke_platform_role,
)
from tests.helpers import (
    Db,
    app_of,
    audit_events,
    audit_events_mentioning,
    call_in_app,
    db_clock,
    insert_platform_role,
    register_ok,
    user_id_of,
)

READ = "permissions:platform_role.read"
ASSIGN = "permissions:platform_role.assign"
MFA = ("pwd", "otp", "mfa")
PASSWORD_ONLY = ("pwd",)


def _in_app[T](client: TestClient, work: Callable[[AsyncSession], Awaitable[T]]) -> T:
    """Run `work` in a session of the app (as `app_rw`) and commit it."""

    async def _run() -> T:
        async with app_of(client).state.session_factory() as session:
            result = await work(session)
            await session.commit()
            return result

    return call_in_app(client, _run)


def _user(client: TestClient, db: Db, username: str) -> uuid.UUID:
    register_ok(client, username=username)
    return uuid.UUID(user_id_of(db, username))


def _row(db: Db, assignment_id: uuid.UUID | str) -> Mapping[str, object]:
    return db.one(
        "SELECT role, lower(valid) AS starts, upper(valid) AS ends, "
        "valid, revoked_at, revoked_by, revoke_reason, granted_by, grant_reason "
        "FROM platform_role_assignments WHERE id = CAST(:id AS uuid)",
        id=str(assignment_id),
    )


def _denied(permission: str) -> float:
    return (
        REGISTRY.get_sample_value("authz_denied_total", {"permission": permission}) or 0
    )


@pytest.fixture
def alice(client: TestClient, db: Db) -> uuid.UUID:
    return _user(client, db, "alice")


@pytest.fixture
def boss(client: TestClient, db: Db) -> Actor:
    """An admin who grants and revokes; the roles of the tests are about alice."""
    return Actor(ActorType.ADMIN, _user(client, db, "boss"))


class TestResolution:
    @pytest.mark.parametrize(
        ("shape", "expected"),
        [
            (("-1 hour", None, False), ({PlatformRole.ADMIN}, True)),
            (("-1 hour", "1 hour", False), ({PlatformRole.ADMIN}, True)),
            (("1 hour", None, False), (set(), True)),
            (("1 hour", "2 hours", False), (set(), True)),
            (("-2 hours", "-1 hour", False), (set(), False)),
            (("-1 hour", None, True), (set(), False)),
            (("1 hour", None, True), (set(), False)),
            (("-2 hours", "1 hour", True), (set(), False)),
        ],
        ids=[
            "active-open",
            "active-until-later",
            "scheduled-open",
            "scheduled-bounded",
            "ended",
            "revoked-active",
            "revoked-scheduled",
            "revoked-bounded",
        ],
    )
    def test_a_range_counts_while_it_contains_now_and_is_not_revoked(
        self,
        client: TestClient,
        db: Db,
        alice: uuid.UUID,
        shape: tuple[str, str | None, bool],
        expected: tuple[Collection[PlatformRole], bool],
    ) -> None:
        """Database clock: `valid` is compared with `now()` in the query.

        `shape` is start, end (intervals from the database's now) and whether
        it is revoked; `expected` the roles held now and whether the user
        holds a role now or from a scheduled start.
        """
        starts, ends, revoked = shape
        roles, holds = expected
        insert_platform_role(
            db, str(alice), "admin", starts=starts, ends=ends, revoked=revoked
        )

        assert _in_app(client, lambda s: platform_roles(s, alice)) == frozenset(roles)
        assert _in_app(client, lambda s: holds_platform_role(s, alice)) is holds

    def test_each_user_has_only_their_own_roles(
        self, client: TestClient, db: Db, alice: uuid.UUID, boss: Actor
    ) -> None:
        assert boss.user_id is not None
        insert_platform_role(db, str(boss.user_id), "superadmin")

        assert _in_app(client, lambda s: platform_roles(s, alice)) == frozenset()
        assert _in_app(client, lambda s: holds_platform_role(s, alice)) is False

    def test_the_roles_of_a_user_add_up(
        self, client: TestClient, db: Db, alice: uuid.UUID
    ) -> None:
        insert_platform_role(db, str(alice), "support")
        insert_platform_role(db, str(alice), "admin", starts="-1 day", ends="1 day")
        insert_platform_role(db, str(alice), "superadmin", starts="1 day")

        roles = _in_app(client, lambda s: platform_roles(s, alice))

        assert roles == {PlatformRole.SUPPORT, PlatformRole.ADMIN}

    @pytest.mark.parametrize(
        ("role", "expected"),
        [
            ("superadmin", {READ, ASSIGN}),
            ("admin", {READ}),
            ("support", {READ}),
        ],
    )
    def test_the_permissions_follow_the_registry_matrix(
        self,
        client: TestClient,
        db: Db,
        alice: uuid.UUID,
        role: str,
        expected: set[str],
    ) -> None:
        insert_platform_role(db, str(alice), role)
        registry = app_of(client).state.registry

        held = _in_app(client, lambda s: platform_permissions(s, alice, registry))

        assert expected <= held
        assert held == registry.platform_role_permissions[PlatformRole(role)]

    def test_a_scheduled_role_grants_no_permission_yet(
        self, client: TestClient, db: Db, alice: uuid.UUID
    ) -> None:
        insert_platform_role(db, str(alice), "superadmin", starts="1 hour")
        registry = app_of(client).state.registry

        assert (
            _in_app(client, lambda s: platform_permissions(s, alice, registry))
            == frozenset()
        )


class TestCheck:
    def _check(
        self,
        client: TestClient,
        user: uuid.UUID,
        permission: str,
        amr: tuple[str, ...],
    ) -> None:
        registry = app_of(client).state.registry
        _in_app(
            client,
            lambda s: check_platform_permission(
                s, registry, user_id=user, amr=amr, permission=permission
            ),
        )

    def test_a_holder_with_a_second_factor_passes(
        self, client: TestClient, db: Db, alice: uuid.UUID
    ) -> None:
        insert_platform_role(db, str(alice), "superadmin")
        before = (_denied(READ), _denied(ASSIGN))

        self._check(client, alice, ASSIGN, MFA)
        self._check(client, alice, READ, MFA)

        assert (_denied(READ), _denied(ASSIGN)) == before

    def test_the_second_factor_alone_is_not_enough(
        self, client: TestClient, alice: uuid.UUID
    ) -> None:
        with pytest.raises(PermissionDeniedError):
            self._check(client, alice, READ, MFA)

    def test_a_permission_the_role_lacks_is_refused(
        self, client: TestClient, db: Db, alice: uuid.UUID
    ) -> None:
        insert_platform_role(db, str(alice), "support")

        self._check(client, alice, READ, MFA)
        with pytest.raises(PermissionDeniedError):
            self._check(client, alice, ASSIGN, MFA)

    def test_a_holder_without_a_second_factor_is_refused_as_mfa_required(
        self, client: TestClient, db: Db, alice: uuid.UUID
    ) -> None:
        insert_platform_role(db, str(alice), "superadmin")

        with pytest.raises(MfaRequiredError):
            self._check(client, alice, ASSIGN, PASSWORD_ONLY)

    def test_the_permission_is_checked_before_the_second_factor(
        self, client: TestClient, alice: uuid.UUID
    ) -> None:
        """Whoever holds nothing learns nothing about MFA from the answer."""
        with pytest.raises(PermissionDeniedError):
            self._check(client, alice, ASSIGN, PASSWORD_ONLY)

    def test_every_refusal_counts_per_permission(
        self, client: TestClient, db: Db, alice: uuid.UUID
    ) -> None:
        before = (_denied(READ), _denied(ASSIGN))
        with pytest.raises(PermissionDeniedError):
            self._check(client, alice, READ, MFA)
        insert_platform_role(db, str(alice), "superadmin")
        with pytest.raises(MfaRequiredError):
            self._check(client, alice, ASSIGN, PASSWORD_ONLY)

        assert (_denied(READ), _denied(ASSIGN)) == (before[0] + 1, before[1] + 1)

    def test_a_revoked_role_stops_counting_at_the_next_check(
        self, client: TestClient, db: Db, alice: uuid.UUID, boss: Actor
    ) -> None:
        """Resolved from the table on every check; nothing is cached."""
        assignment = insert_platform_role(db, str(alice), "superadmin")
        self._check(client, alice, ASSIGN, MFA)

        async def _revoke(s: AsyncSession) -> None:
            [row] = await lock_open_assignments(s, alice)
            await revoke_platform_role(s, row, actor=boss)

        _in_app(client, _revoke)

        with pytest.raises(PermissionDeniedError):
            self._check(client, alice, ASSIGN, MFA)
        assert _row(db, assignment)["revoked_at"] is not None


class TestGrant:
    def test_a_grant_starts_now_and_stays_until_revoked(
        self, client: TestClient, db: Db, alice: uuid.UUID, boss: Actor
    ) -> None:
        before = db_clock(db)

        assignment = _in_app(
            client,
            lambda s: grant_platform_role(
                s, user_id=alice, role=PlatformRole.ADMIN, actor=boss, reason="rota"
            ),
        )

        after = db_clock(db)
        row = _row(db, assignment.id)
        assert isinstance(row["starts"], datetime)
        assert before <= row["starts"] <= after
        assert row["ends"] is None
        assert (row["role"], row["granted_by"], row["grant_reason"]) == (
            "admin",
            boss.user_id,
            "rota",
        )
        assert row["revoked_at"] is None
        assert _in_app(client, lambda s: platform_roles(s, alice)) == {
            PlatformRole.ADMIN
        }

    def test_a_start_in_the_past_counts_as_now(
        self, client: TestClient, db: Db, alice: uuid.UUID, boss: Actor
    ) -> None:
        """The history never claims the role was held before it was granted."""
        before = db_clock(db)

        assignment = _in_app(
            client,
            lambda s: grant_platform_role(
                s,
                user_id=alice,
                role=PlatformRole.SUPPORT,
                actor=boss,
                starts_at=before - timedelta(days=30),
            ),
        )

        after = db_clock(db)
        starts = _row(db, assignment.id)["starts"]
        assert isinstance(starts, datetime)
        assert before <= starts <= after

    def test_a_future_start_is_kept_and_the_role_waits(
        self, client: TestClient, db: Db, alice: uuid.UUID, boss: Actor
    ) -> None:
        start = datetime.now(UTC) + timedelta(days=1)
        end = start + timedelta(days=2)

        assignment = _in_app(
            client,
            lambda s: grant_platform_role(
                s,
                user_id=alice,
                role=PlatformRole.ADMIN,
                actor=boss,
                starts_at=start,
                ends_at=end,
            ),
        )

        row = _row(db, assignment.id)
        assert (row["starts"], row["ends"]) == (start, end)
        assert _in_app(client, lambda s: platform_roles(s, alice)) == frozenset()
        assert _in_app(client, lambda s: holds_platform_role(s, alice)) is True

    @pytest.mark.parametrize(
        ("starts", "ends"),
        [
            (None, timedelta(hours=-1)),
            (None, timedelta(0)),
            (timedelta(days=1), timedelta(days=1)),
            (timedelta(days=1), timedelta(hours=1)),
            (timedelta(days=-1), timedelta(hours=-2)),
        ],
        ids=[
            "end-in-the-past",
            "end-now",
            "end-equals-start",
            "end-before-start",
            "past-range",
        ],
    )
    def test_the_end_must_be_after_the_start(
        self,
        client: TestClient,
        db: Db,
        alice: uuid.UUID,
        boss: Actor,
        starts: timedelta | None,
        ends: timedelta,
    ) -> None:
        # The database clock: the transaction starts after this reading, so an
        # end equal to it is not after the start on any host clock.
        now = db_clock(db)

        with pytest.raises(InvalidValidityRangeError):
            _in_app(
                client,
                lambda s: grant_platform_role(
                    s,
                    user_id=alice,
                    role=PlatformRole.ADMIN,
                    actor=boss,
                    starts_at=now + starts if starts is not None else None,
                    ends_at=now + ends,
                ),
            )

        assert db.scalar("SELECT count(*) FROM platform_role_assignments") == 0
        assert not audit_events(db, "core.platform_role_granted")

    @pytest.mark.parametrize(
        ("existing", "new", "rows_after"),
        [
            ((-1, None, False), (None, None), 1),
            ((-1, 2, False), (None, 1), 1),
            ((1, 3, False), (2, 4), 1),
            ((1, 3, False), (0.5, 4), 1),
            ((1, 3, False), (3, 4), 2),
            ((2, 3, False), (None, 2), 2),
            ((-2, -1, False), (None, None), 2),
            ((-1, None, True), (None, None), 2),
            ((1, None, True), (1, 2), 2),
        ],
        ids=[
            "open-vs-open",
            "active-vs-bounded",
            "scheduled-overlap-tail",
            "scheduled-overlap-head",
            "back-to-back-after",
            "back-to-back-before",
            "ended-before",
            "revoked-active",
            "revoked-scheduled",
        ],
    )
    def test_overlap_is_a_conflict_unless_the_ranges_only_touch(
        self,
        client: TestClient,
        db: Db,
        alice: uuid.UUID,
        boss: Actor,
        existing: tuple[float, float | None, bool],
        new: tuple[float | None, float | None],
        rows_after: int,
    ) -> None:
        """Half-open ranges: `[a, b)` and `[b, c)` share no instant.

        Both ranges come from one Python `base`, so the touching cases touch
        exactly, whatever the database clock says. A conflict leaves the one
        row that was there; a grant adds a second.
        """
        base = datetime.now(UTC)

        def _at(hours: float | None) -> datetime | None:
            return None if hours is None else base + timedelta(hours=hours)

        start, end, revoked = existing
        db.execute(
            "INSERT INTO platform_role_assignments "
            "(id, user_id, role, valid, revoked_at) VALUES "
            "(gen_random_uuid(), CAST(:u AS uuid), 'admin', "
            "tstzrange(CAST(:s AS timestamptz), CAST(:e AS timestamptz), '[)'), "
            "CASE WHEN CAST(:r AS boolean) THEN now() END)",
            u=str(alice),
            s=_at(start),
            e=_at(end),
            r=revoked,
        )

        async def _grant(s: AsyncSession) -> None:
            await grant_platform_role(
                s,
                user_id=alice,
                role=PlatformRole.ADMIN,
                actor=boss,
                starts_at=_at(new[0]),
                ends_at=_at(new[1]),
            )

        if rows_after == 1:
            with pytest.raises(PlatformRoleOverlapError):
                _in_app(client, _grant)
        else:
            _in_app(client, _grant)
        assert db.scalar("SELECT count(*) FROM platform_role_assignments") == rows_after

    def test_another_role_or_another_user_does_not_overlap(
        self, client: TestClient, db: Db, alice: uuid.UUID, boss: Actor
    ) -> None:
        insert_platform_role(db, str(alice), "admin")
        boss_id = boss.user_id
        assert boss_id is not None
        insert_platform_role(db, str(boss_id), "support")

        async def _grant(s: AsyncSession) -> None:
            await grant_platform_role(
                s, user_id=alice, role=PlatformRole.SUPPORT, actor=boss
            )
            await grant_platform_role(
                s, user_id=boss_id, role=PlatformRole.ADMIN, actor=boss
            )

        _in_app(client, _grant)

        assert db.scalar("SELECT count(*) FROM platform_role_assignments") == 4

    def test_the_grant_is_audited_without_the_free_text(
        self, client: TestClient, db: Db, alice: uuid.UUID, boss: Actor
    ) -> None:
        end = datetime.now(UTC) + timedelta(days=1)

        assignment = _in_app(
            client,
            lambda s: grant_platform_role(
                s,
                user_id=alice,
                role=PlatformRole.ADMIN,
                actor=boss,
                ends_at=end,
                reason="covering for Carla Nordmann",
                ip_address="203.0.113.7",
            ),
        )

        [event] = audit_events(db, "core.platform_role_granted", "alice")
        assert event["actor_type"] == "admin"
        assert str(event["actor_pseudonym"]) == str(
            db.scalar(
                "SELECT pseudonym FROM audit_subjects WHERE user_id = CAST(:u AS uuid)",
                u=str(boss.user_id),
            )
        )
        assert event["details"]["assignment_id"] == str(assignment.id)
        assert event["details"]["role"] == "admin"
        assert event["details"]["ends_at"] == end.isoformat()
        assert str(event["ip_address"]) == "203.0.113.7"
        assert "Nordmann" not in str(event["details"])
        assert audit_events_mentioning(db, "Nordmann") == 0

    def test_a_system_grant_has_no_granting_user(
        self, client: TestClient, db: Db, alice: uuid.UUID
    ) -> None:
        assignment = _in_app(
            client,
            lambda s: grant_platform_role(
                s, user_id=alice, role=PlatformRole.SUPERADMIN, actor=SYSTEM_ACTOR
            ),
        )

        assert _row(db, assignment.id)["granted_by"] is None
        [event] = audit_events(db, "core.platform_role_granted", "alice")
        assert event["actor_type"] == "system"
        assert event["actor_pseudonym"] is None

    def test_a_rolled_back_grant_leaves_neither_row_nor_event(
        self, client: TestClient, db: Db, alice: uuid.UUID, boss: Actor
    ) -> None:
        """The event is part of the caller's transaction."""

        async def _grant_then_fail(s: AsyncSession) -> None:
            await grant_platform_role(
                s, user_id=alice, role=PlatformRole.ADMIN, actor=boss
            )
            raise RuntimeError("the caller fails after the grant")

        with pytest.raises(RuntimeError, match="after the grant"):
            _in_app(client, _grant_then_fail)

        assert db.scalar("SELECT count(*) FROM platform_role_assignments") == 0
        assert not audit_events(db, "core.platform_role_granted")


class TestRevoke:
    async def _revoke(
        self, s: AsyncSession, user: uuid.UUID, actor: Actor, reason: str | None
    ) -> None:
        [row] = await lock_open_assignments(s, user)
        await revoke_platform_role(s, row, actor=actor, reason=reason)

    def test_revoking_an_active_role_ends_the_range_now(
        self, client: TestClient, db: Db, alice: uuid.UUID, boss: Actor
    ) -> None:
        assignment = insert_platform_role(db, str(alice), "admin")
        before = _row(db, assignment)["starts"]
        before_call = db_clock(db)

        _in_app(client, lambda s: self._revoke(s, alice, boss, "left the team"))

        row = _row(db, assignment)
        assert row["starts"] == before
        assert isinstance(row["revoked_at"], datetime)
        assert row["ends"] == row["revoked_at"]
        assert before_call <= row["revoked_at"] <= db_clock(db)
        assert (row["revoked_by"], row["revoke_reason"]) == (
            boss.user_id,
            "left the team",
        )
        assert _in_app(client, lambda s: platform_roles(s, alice)) == frozenset()
        assert _in_app(client, lambda s: holds_platform_role(s, alice)) is False

    def test_revoking_a_scheduled_role_keeps_its_range_for_the_history(
        self, client: TestClient, db: Db, alice: uuid.UUID, boss: Actor
    ) -> None:
        assignment = insert_platform_role(
            db, str(alice), "admin", starts="1 day", ends="2 days"
        )
        before = _row(db, assignment)

        _in_app(client, lambda s: self._revoke(s, alice, boss, None))

        row = _row(db, assignment)
        assert (row["starts"], row["ends"]) == (before["starts"], before["ends"])
        assert row["revoked_at"] is not None
        assert _in_app(client, lambda s: holds_platform_role(s, alice)) is False

    def test_a_revocation_is_audited_without_the_free_text(
        self, client: TestClient, db: Db, alice: uuid.UUID, boss: Actor
    ) -> None:
        assignment = insert_platform_role(db, str(alice), "support")

        _in_app(
            client,
            lambda s: self._revoke(s, alice, boss, "complaint by Carla Nordmann"),
        )

        [event] = audit_events(db, "core.platform_role_revoked", "alice")
        assert event["actor_type"] == "admin"
        assert event["details"] == {"assignment_id": assignment, "role": "support"}
        assert audit_events_mentioning(db, "Nordmann") == 0
        assert _row(db, assignment)["revoke_reason"] == "complaint by Carla Nordmann"

    def test_revoke_all_takes_the_active_and_the_scheduled_roles_only(
        self, client: TestClient, db: Db, alice: uuid.UUID, boss: Actor
    ) -> None:
        active = insert_platform_role(db, str(alice), "admin")
        scheduled = insert_platform_role(db, str(alice), "superadmin", starts="1 day")
        ended = insert_platform_role(
            db, str(alice), "support", starts="-2 days", ends="-1 day"
        )
        revoked = insert_platform_role(db, str(alice), "support", revoked=True)
        other = insert_platform_role(db, str(boss.user_id), "admin")
        reason = "mfa_removed_by_admin"

        count = _in_app(
            client,
            lambda s: revoke_all_platform_roles(s, alice, actor=boss, reason=reason),
        )

        assert count == 2
        for assignment in (active, scheduled):
            assert _row(db, assignment)["revoke_reason"] == reason
        assert _row(db, ended)["revoked_at"] is None
        assert _row(db, revoked)["revoke_reason"] is None
        assert _row(db, other)["revoked_at"] is None
        events = audit_events(db, "core.platform_role_revoked", "alice")
        assert {e["details"]["assignment_id"] for e in events} == {active, scheduled}

    def test_revoke_all_without_roles_changes_nothing(
        self, client: TestClient, db: Db, alice: uuid.UUID, boss: Actor
    ) -> None:
        count = _in_app(
            client,
            lambda s: revoke_all_platform_roles(s, alice, actor=boss, reason="x"),
        )

        assert count == 0
        assert not audit_events(db, "core.platform_role_revoked")

    def test_the_lock_helper_skips_closed_assignments_and_filters_by_id(
        self, client: TestClient, db: Db, alice: uuid.UUID
    ) -> None:
        open_one = insert_platform_role(db, str(alice), "admin")
        scheduled = insert_platform_role(db, str(alice), "support", starts="1 day")
        insert_platform_role(
            db, str(alice), "superadmin", starts="-2 days", ends="-1 day"
        )
        insert_platform_role(db, str(alice), "superadmin", revoked=True)

        async def _ids(s: AsyncSession, only: str | None = None) -> list[str]:
            rows = await lock_open_assignments(
                s, alice, uuid.UUID(only) if only else None
            )
            return [str(row.id) for row in rows]

        assert sorted(_in_app(client, _ids)) == sorted([open_one, scheduled])
        assert _in_app(client, lambda s: _ids(s, scheduled)) == [scheduled]


class TestTable:
    def test_the_application_role_can_neither_delete_nor_truncate(
        self, db: Db, rw_engine: Engine, alice: uuid.UUID
    ) -> None:
        """Rows are never deleted: revoking sets columns, the table is the history."""
        insert_platform_role(db, str(alice), "admin")

        with (
            rw_engine.connect() as conn,
            pytest.raises(ProgrammingError, match="permission denied"),
        ):
            conn.execute(text("DELETE FROM platform_role_assignments"))
        with (
            rw_engine.connect() as conn,
            pytest.raises(ProgrammingError, match="permission denied"),
        ):
            conn.execute(text("TRUNCATE platform_role_assignments"))

        assert db.scalar("SELECT count(*) FROM platform_role_assignments") == 1

    def test_the_application_role_can_still_read_insert_and_update(
        self, rw_engine: Engine, alice: uuid.UUID
    ) -> None:
        with rw_engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO platform_role_assignments "
                    "(id, user_id, role, valid) VALUES "
                    "(gen_random_uuid(), :u, 'admin', tstzrange(now(), NULL, '[)'))"
                ),
                {"u": alice},
            )
            conn.execute(
                text("UPDATE platform_role_assignments SET revoked_at = now()")
            )
            assert (
                conn.execute(
                    text("SELECT count(*) FROM platform_role_assignments")
                ).scalar()
                == 1
            )

    def test_a_range_without_a_start_is_refused(self, db: Db, alice: uuid.UUID) -> None:
        """An open start would make the role active since forever."""
        with pytest.raises(IntegrityError, match="valid_has_start"):
            db.execute(
                "INSERT INTO platform_role_assignments (id, user_id, role, valid) "
                "VALUES (gen_random_uuid(), CAST(:u AS uuid), 'admin', "
                "tstzrange(NULL, now()))",
                u=str(alice),
            )

    def test_an_unknown_role_value_is_refused(self, db: Db, alice: uuid.UUID) -> None:
        with pytest.raises(IntegrityError, match="platformrole"):
            insert_platform_role(db, str(alice), "owner")
