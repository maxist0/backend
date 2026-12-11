"""Changing runtime flags and settings on real Postgres: rows, audit events, reload."""

import json
import uuid
from collections.abc import Awaitable, Callable

import pytest
from fastapi import APIRouter
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import (
    ActorType,
    Flag,
    Module,
    RuntimeSetting,
    flag_enabled,
    runtime_setting,
)
from app.core.audit import SYSTEM_ACTOR, Actor
from app.core.registry import build_registry, kill_switch_name
from app.core.runtime import (
    RuntimeConfigError,
    SubjectType,
    clear_flag,
    clear_flag_override,
    install_runtime,
    read_snapshot,
    reload_runtime,
    reset_setting,
    set_flag,
    set_flag_override,
    set_setting,
)
from tests.helpers import Db, app_of, call_in_app, log_events, reset_runtime

REGISTRY = build_registry(
    [
        Module(
            name="notes",
            router=APIRouter(),
            flags=(Flag(name="notes.pinning", description="probe"),),
            runtime_settings=(
                RuntimeSetting(
                    name="notes.max_length",
                    description="probe",
                    default=500,
                    minimum=1,
                    maximum=10_000,
                ),
                RuntimeSetting(name="notes.ratio", description="probe", default=0.5),
            ),
        )
    ]
)
KILL_SWITCH = kill_switch_name("notes")


@pytest.fixture(autouse=True)
def _probe_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    reset_runtime(monkeypatch)
    install_runtime(REGISTRY)


def _in_session[T](
    client: TestClient, use: Callable[[AsyncSession], Awaitable[T]]
) -> T:
    async def _run() -> T:
        async with app_of(client).state.session_factory() as session:
            return await use(session)

    return call_in_app(client, _run)


def _reload(client: TestClient) -> None:
    call_in_app(client, lambda: reload_runtime(app_of(client).state.session_factory))


def _events(db: Db, event_type: str) -> list[dict[str, object]]:
    return [
        dict(row)
        for row in db.rows(
            "SELECT actor_type, actor_pseudonym, org_id, target_type, target_ref, "
            "details FROM audit_events WHERE event_type = :t ORDER BY id",
            t=event_type,
        )
    ]


async def _set_undeclared(s: AsyncSession) -> None:
    await set_flag(s, REGISTRY, "notes.unknown", enabled=True, actor=SYSTEM_ACTOR)


async def _set_percent_above_100(s: AsyncSession) -> None:
    await set_flag(
        s,
        REGISTRY,
        "notes.pinning",
        enabled=True,
        rollout_percent=101,
        actor=SYSTEM_ACTOR,
    )


async def _roll_out_kill_switch(s: AsyncSession) -> None:
    await set_flag(
        s, REGISTRY, KILL_SWITCH, enabled=True, rollout_percent=50, actor=SYSTEM_ACTOR
    )


async def _override_kill_switch(s: AsyncSession) -> None:
    await set_flag_override(
        s,
        REGISTRY,
        KILL_SWITCH,
        SubjectType.USER,
        uuid.uuid4(),
        enabled=False,
        actor=SYSTEM_ACTOR,
    )


class TestFlags:
    def test_set_and_clear_write_the_row_and_an_audit_event(
        self, client: TestClient, db: Db
    ) -> None:
        _in_session(
            client,
            lambda s: set_flag(
                s,
                REGISTRY,
                "notes.pinning",
                enabled=False,
                rollout_percent=25,
                actor=SYSTEM_ACTOR,
            ),
        )
        _in_session(
            client,
            lambda s: set_flag(
                s, REGISTRY, "notes.pinning", enabled=True, actor=SYSTEM_ACTOR
            ),
        )

        row = db.one("SELECT enabled, rollout_percent FROM runtime_flags")
        assert (row["enabled"], row["rollout_percent"]) == (True, None)

        cleared = _in_session(
            client,
            lambda s: clear_flag(s, REGISTRY, "notes.pinning", actor=SYSTEM_ACTOR),
        )
        again = _in_session(
            client,
            lambda s: clear_flag(s, REGISTRY, "notes.pinning", actor=SYSTEM_ACTOR),
        )

        assert (cleared, again) == (True, False)
        assert db.scalar("SELECT count(*) FROM runtime_flags") == 0
        events = _events(db, "core.flag_changed")
        assert [e["details"] for e in events] == [
            {
                "flag": "notes.pinning",
                "old_enabled": None,
                "old_rollout_percent": None,
                "new_enabled": False,
                "new_rollout_percent": 25,
            },
            {
                "flag": "notes.pinning",
                "old_enabled": False,
                "old_rollout_percent": 25,
                "new_enabled": True,
                "new_rollout_percent": None,
            },
            {
                "flag": "notes.pinning",
                "old_enabled": True,
                "old_rollout_percent": None,
                "new_enabled": None,
                "new_rollout_percent": None,
            },
        ]
        assert {e["actor_type"] for e in events} == {"system"}

    @pytest.mark.parametrize(
        ("change", "message"),
        [
            (_set_undeclared, "not declared"),
            (_set_percent_above_100, "between 0 and 100"),
            (_roll_out_kill_switch, "takes no rollout"),
            (_override_kill_switch, "takes no overrides"),
        ],
        ids=["undeclared", "percent", "kill-switch-rollout", "kill-switch-override"],
    )
    def test_refused_changes_write_nothing(
        self,
        client: TestClient,
        db: Db,
        change: Callable[[AsyncSession], Awaitable[None]],
        message: str,
    ) -> None:
        with pytest.raises(RuntimeConfigError, match=message):
            _in_session(client, change)

        assert db.scalar("SELECT count(*) FROM runtime_flags") == 0
        assert db.scalar("SELECT count(*) FROM runtime_flag_overrides") == 0
        assert db.scalar("SELECT count(*) FROM audit_events") == 0

    def test_a_kill_switch_can_be_switched_off_and_back(
        self, client: TestClient, db: Db
    ) -> None:
        _in_session(
            client,
            lambda s: set_flag(
                s, REGISTRY, KILL_SWITCH, enabled=False, actor=SYSTEM_ACTOR
            ),
        )

        assert db.scalar("SELECT enabled FROM runtime_flags") is False


class TestOverrides:
    def test_a_user_override_audits_the_user_as_pseudonym(
        self, client: TestClient, db: Db
    ) -> None:
        user = uuid.uuid4()
        admin = Actor(ActorType.ADMIN, uuid.uuid4())

        _in_session(
            client,
            lambda s: set_flag_override(
                s,
                REGISTRY,
                "notes.pinning",
                SubjectType.USER,
                user,
                enabled=True,
                actor=admin,
            ),
        )
        removed = _in_session(
            client,
            lambda s: clear_flag_override(
                s, REGISTRY, "notes.pinning", SubjectType.USER, user, actor=admin
            ),
        )

        assert removed is True
        assert db.scalar("SELECT count(*) FROM runtime_flag_overrides") == 0
        events = _events(db, "core.flag_override_changed")
        assert [(e["details"]["old"], e["details"]["new"]) for e in events] == [  # type: ignore[index]  # details is a JSON object
            (None, True),
            (True, None),
        ]
        assert all(e["target_type"] == "user" for e in events)
        assert str(user) not in json.dumps([str(e) for e in events])
        assert all(e["actor_pseudonym"] is not None for e in events)

    def test_an_org_override_stores_the_org(self, client: TestClient, db: Db) -> None:
        org = uuid.uuid4()

        _in_session(
            client,
            lambda s: set_flag_override(
                s,
                REGISTRY,
                "notes.pinning",
                SubjectType.ORG,
                org,
                enabled=False,
                actor=SYSTEM_ACTOR,
            ),
        )

        assert db.scalar("SELECT enabled FROM runtime_flag_overrides") is False
        assert _events(db, "core.flag_override_changed")[0]["org_id"] == org

    def test_clearing_a_missing_override_does_nothing(
        self, client: TestClient, db: Db
    ) -> None:
        removed = _in_session(
            client,
            lambda s: clear_flag_override(
                s,
                REGISTRY,
                "notes.pinning",
                SubjectType.ORG,
                uuid.uuid4(),
                actor=SYSTEM_ACTOR,
            ),
        )

        assert removed is False
        assert db.scalar("SELECT count(*) FROM audit_events") == 0


class TestSettings:
    def test_set_converts_to_the_declared_type_and_reset_removes_it(
        self, client: TestClient, db: Db
    ) -> None:
        stored = _in_session(
            client,
            lambda s: set_setting(s, REGISTRY, "notes.ratio", 1, actor=SYSTEM_ACTOR),
        )
        reset = _in_session(
            client,
            lambda s: reset_setting(s, REGISTRY, "notes.ratio", actor=SYSTEM_ACTOR),
        )

        assert stored == 1.0
        assert isinstance(stored, float)
        assert reset is True
        assert db.scalar("SELECT count(*) FROM runtime_settings") == 0
        assert [e["details"] for e in _events(db, "core.setting_changed")] == [
            {"setting": "notes.ratio", "old": None, "new": "1.0"},
            {"setting": "notes.ratio", "old": "1.0", "new": None},
        ]

    def test_a_value_outside_the_bounds_is_refused(
        self, client: TestClient, db: Db
    ) -> None:
        with pytest.raises(RuntimeConfigError, match="at most 10000"):
            _in_session(
                client,
                lambda s: set_setting(
                    s, REGISTRY, "notes.max_length", 10_001, actor=SYSTEM_ACTOR
                ),
            )

        assert db.scalar("SELECT count(*) FROM runtime_settings") == 0


class TestSnapshot:
    def test_reload_makes_the_stored_values_current(self, client: TestClient) -> None:
        user = uuid.uuid4()
        _in_session(
            client,
            lambda s: set_flag(
                s, REGISTRY, "notes.pinning", enabled=True, actor=SYSTEM_ACTOR
            ),
        )
        _in_session(
            client,
            lambda s: set_flag_override(
                s,
                REGISTRY,
                "notes.pinning",
                SubjectType.USER,
                user,
                enabled=False,
                actor=SYSTEM_ACTOR,
            ),
        )
        _in_session(
            client,
            lambda s: set_setting(
                s, REGISTRY, "notes.max_length", 42, actor=SYSTEM_ACTOR
            ),
        )
        assert flag_enabled("notes.pinning") is False

        _reload(client)

        assert flag_enabled("notes.pinning") is True
        assert flag_enabled("notes.pinning", user_id=user) is False
        assert runtime_setting("notes.max_length", int) == 42

    def test_rows_that_do_not_fit_their_declaration_are_ignored(
        self, client: TestClient, db: Db, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Written past the service (sqladmin, an old release, a removed module)."""
        db.execute(
            "INSERT INTO runtime_flags (name, enabled, rollout_percent) VALUES "
            "('gone.flag', true, NULL), (:kill, false, 30)",
            kill=KILL_SWITCH,
        )
        db.execute(
            "INSERT INTO runtime_flag_overrides (flag, subject_type, subject_id, "
            "enabled) VALUES (:kill, 'user', :u, true)",
            kill=KILL_SWITCH,
            u=uuid.uuid4(),
        )
        db.execute(
            "INSERT INTO runtime_settings (name, value) VALUES "
            "('notes.max_length', '\"long\"'), ('notes.ratio', '0'), "
            "('gone.setting', '1')"
        )

        snapshot = _in_session(client, lambda s: read_snapshot(s, REGISTRY))

        assert set(snapshot.flags) == {KILL_SWITCH}
        assert snapshot.flags[KILL_SWITCH].enabled is False
        assert snapshot.flags[KILL_SWITCH].rollout_percent is None
        assert snapshot.overrides == {}
        assert dict(snapshot.settings) == {"notes.ratio": 0.0}
        assert {e["event"] for e in log_events(caplog)} >= {
            "runtime.kill_switch_rollout_ignored",
            "runtime.kill_switch_override_ignored",
            "runtime.invalid_setting_ignored",
        }
