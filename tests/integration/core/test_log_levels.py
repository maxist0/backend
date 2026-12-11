"""Runtime log levels on real Redis and Postgres: stored, audited, followed."""

import asyncio
import logging
import time
from collections.abc import Callable, Iterator
from typing import Never

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import SYSTEM_ACTOR
from app.core.log_levels import (
    LogLevelError,
    clear_log_level,
    list_log_levels,
    reset_log_levels,
    set_log_level,
)
from tests.helpers import Db, app_of, call_in_app, stored_log_levels

AUDIT_LOGGER = "app.modules.audit"
PROPAGATION_SECONDS = 1.0
EVENT = "core.log_level_changed"


@pytest.fixture(autouse=True)
def _no_overrides_left() -> Iterator[None]:
    """The app applied the levels to this test process's loggers."""
    yield
    reset_log_levels()


async def _until(condition: Callable[[], bool], seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        await asyncio.sleep(0.01)
    return condition()


def _level() -> int:
    return logging.getLogger(AUDIT_LOGGER).level


def _stored() -> dict[str, tuple[str, int]]:
    overrides, _key_ttl = stored_log_levels()
    return overrides


def _audit_details(db: Db) -> list[dict[str, object]]:
    return [
        row["details"]
        for row in db.rows(
            "SELECT details FROM audit_events WHERE event_type = :e ORDER BY id",
            e=EVENT,
        )
    ]


class TestChanges:
    def test_set_stores_a_bounded_field_audits_and_the_app_follows(
        self, client: TestClient, db: Db
    ) -> None:
        app = app_of(client)

        async def scenario() -> bool:
            async with app.state.session_factory() as session:
                stored = await set_log_level(
                    session,
                    app.state.redis,
                    "audit",
                    "debug",
                    ttl_seconds=600,
                    actor=SYSTEM_ACTOR,
                )
            assert stored == "DEBUG"
            return await _until(lambda: _level() == logging.DEBUG, PROPAGATION_SECONDS)

        assert call_in_app(client, scenario) is True
        overrides, key_ttl = stored_log_levels()
        [(target, (level, left_ms))] = overrides.items()
        assert (target, level) == ("audit", "DEBUG")
        assert 590_000 < left_ms <= 600_000
        # The hash outlives every field by at most one maximum TTL.
        assert 3590 < key_ttl <= 3600
        assert _audit_details(db) == [
            {
                "target": "audit",
                "old_level": None,
                "new_level": "DEBUG",
                "ttl_seconds": 600,
            }
        ]
        assert db.scalar("SELECT actor_type FROM audit_events") == "system"

    def test_clear_removes_the_field_and_the_app_reverts(
        self, client: TestClient, db: Db
    ) -> None:
        app = app_of(client)

        async def scenario() -> tuple[bool, bool, bool]:
            async with app.state.session_factory() as session:
                await set_log_level(
                    session,
                    app.state.redis,
                    "audit",
                    "WARNING",
                    ttl_seconds=600,
                    actor=SYSTEM_ACTOR,
                )
                assert await _until(lambda: _level() == logging.WARNING, 1.0)
                first = await clear_log_level(
                    session, app.state.redis, "audit", actor=SYSTEM_ACTOR
                )
                second = await clear_log_level(
                    session, app.state.redis, "audit", actor=SYSTEM_ACTOR
                )
            reverted = await _until(
                lambda: _level() == logging.NOTSET, PROPAGATION_SECONDS
            )
            return first, second, reverted

        assert call_in_app(client, scenario) == (True, False, True)
        assert _stored() == {}
        details = _audit_details(db)
        assert [(d["old_level"], d["new_level"]) for d in details] == [
            (None, "WARNING"),
            ("WARNING", None),
        ]

    def test_list_shows_the_overrides_by_target(self, client: TestClient) -> None:
        app = app_of(client)

        async def scenario() -> list[tuple[str, str]]:
            async with app.state.session_factory() as session:
                for target, level in (("core.outbox", "DEBUG"), ("auth", "ERROR")):
                    await set_log_level(
                        session,
                        app.state.redis,
                        target,
                        level,
                        ttl_seconds=60,
                        actor=SYSTEM_ACTOR,
                    )
            overrides = await list_log_levels(app.state.redis)
            return [(o.target, o.level) for o in overrides]

        assert call_in_app(client, scenario) == [
            ("auth", "ERROR"),
            ("core.outbox", "DEBUG"),
        ]

    @pytest.mark.parametrize(
        ("target", "level", "ttl"),
        [("taskiq", "DEBUG", 60), ("audit", "TRACE", 60), ("audit", "DEBUG", 3601)],
    )
    def test_a_refused_change_touches_neither_redis_nor_the_trail(
        self, client: TestClient, db: Db, target: str, level: str, ttl: int
    ) -> None:
        app = app_of(client)

        async def scenario() -> None:
            async with app.state.session_factory() as session:
                with pytest.raises(LogLevelError):
                    await set_log_level(
                        session,
                        app.state.redis,
                        target,
                        level,
                        ttl_seconds=ttl,
                        actor=SYSTEM_ACTOR,
                    )

        call_in_app(client, scenario)
        assert _stored() == {}
        assert _audit_details(db) == []


class TestFailedCommit:
    """A change never stays live without its audit event."""

    @staticmethod
    def _break_commit(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
        async def commit() -> Never:
            raise OperationalError("COMMIT", {}, Exception("database went away"))

        monkeypatch.setattr(session, "commit", commit)

    def test_a_new_override_is_removed_again(
        self, client: TestClient, db: Db, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app = app_of(client)

        async def scenario() -> None:
            async with app.state.session_factory() as session:
                self._break_commit(session, monkeypatch)
                with pytest.raises(OperationalError):
                    await set_log_level(
                        session,
                        app.state.redis,
                        "audit",
                        "DEBUG",
                        ttl_seconds=60,
                        actor=SYSTEM_ACTOR,
                    )

        call_in_app(client, scenario)
        assert _stored() == {}
        assert _audit_details(db) == []

    def test_a_replaced_override_comes_back_with_its_ttl(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app = app_of(client)

        async def scenario() -> None:
            async with app.state.session_factory() as session:
                await set_log_level(
                    session,
                    app.state.redis,
                    "audit",
                    "INFO",
                    ttl_seconds=120,
                    actor=SYSTEM_ACTOR,
                )
            async with app.state.session_factory() as session:
                self._break_commit(session, monkeypatch)
                with pytest.raises(OperationalError):
                    await set_log_level(
                        session,
                        app.state.redis,
                        "audit",
                        "DEBUG",
                        ttl_seconds=3600,
                        actor=SYSTEM_ACTOR,
                    )

        call_in_app(client, scenario)
        [(level, left_ms)] = _stored().values()
        assert level == "INFO"
        assert 110_000 < left_ms <= 120_000
