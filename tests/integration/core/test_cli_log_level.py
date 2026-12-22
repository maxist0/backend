"""`python -m app.cli log-level ...` on the real database and Redis."""

import logging
import os
import socket
from collections.abc import Iterator
from typing import cast

import pytest
import redis as redis_sync
from redis.client import PubSub

from app import cli
from app.core.config import get_settings
from app.core.control import CONTROL_CHANNEL, LOG_LEVELS_CHANGED
from app.core.log_levels import LOG_LEVELS_KEY, log_targets
from app.core.logging import root_level
from app.core.registry import build_registry
from app.modules import MODULES
from tests.helpers import Db, replace_with_string, stored_log_levels


@pytest.fixture
def control_messages() -> Iterator[PubSub]:
    """A subscriber of the control channel, as a running process has one."""
    with redis_sync.Redis(host="localhost", port=int(os.environ["CACHE_PORT"])) as r:
        pubsub = r.pubsub()
        pubsub.subscribe(CONTROL_CHANNEL)
        yield pubsub
        pubsub.close()


def _received(pubsub: PubSub) -> list[bytes]:
    messages: list[bytes] = []
    while True:
        message = cast("dict[str, object] | None", pubsub.get_message(timeout=1.0))
        if message is None:
            return messages
        data = message["data"]
        if message["type"] == "message" and isinstance(data, bytes):
            messages.append(data)


def _closed_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def test_set_stores_audits_and_announces(
    db: Db, capsys: pytest.CaptureFixture[str], control_messages: PubSub
) -> None:
    assert cli.main(["log-level", "set", "audit", "debug", "--ttl", "10m"]) == 0

    assert capsys.readouterr().out == "OK audit DEBUG for 10m 0s\n"
    overrides, _key_ttl = stored_log_levels()
    level, left_ms = overrides["audit"]
    assert level == "DEBUG"
    assert 590_000 < left_ms <= 600_000
    row = db.one(
        "SELECT actor_type, details FROM audit_events "
        "WHERE event_type = 'core.log_level_changed'"
    )
    assert row["actor_type"] == "system"
    assert row["details"]["ttl_seconds"] == 600
    assert _received(control_messages) == [LOG_LEVELS_CHANGED.encode()]


def test_set_and_clear_record_the_reason(db: Db) -> None:
    reason = ["--reason-category", "debugging", "--reason", "ticket 12"]

    assert cli.main(["log-level", "set", "audit", "DEBUG", *reason]) == 0
    assert cli.main(["log-level", "clear", "audit", *reason]) == 0

    rows = db.rows(
        "SELECT e.details, p.reason FROM audit_events e "
        "JOIN audit_event_pii p ON p.event_id = e.id "
        "WHERE e.event_type = 'core.log_level_changed' ORDER BY e.id"
    )
    assert [(r["details"]["reason_category"], r["reason"]) for r in rows] == [
        ("debugging", "ticket 12"),
        ("debugging", "ticket 12"),
    ]


def test_the_default_ttl_is_fifteen_minutes_and_list_active_shows_it(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert cli.main(["log-level", "set", "core.outbox", "WARNING"]) == 0
    assert cli.main(["log-level", "set", "auth", "error", "--ttl", "30s"]) == 0
    capsys.readouterr()

    assert cli.main(["log-level", "list", "--active"]) == 0

    lines = [line.split() for line in capsys.readouterr().out.splitlines()]
    assert [line[:3] for line in lines] == [
        ["auth", "ERROR", "override,"],
        ["core.outbox", "WARNING", "override,"],
    ]
    assert lines[0][3:] in (["29s", "left"], ["30s", "left"])
    assert lines[1][3:] in (["15m", "0s", "left"], ["14m", "59s", "left"])


def test_list_shows_every_target_with_its_effective_level(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A core area without its own override inherits the one of `core`."""
    assert cli.main(["log-level", "set", "core", "WARNING"]) == 0
    assert cli.main(["log-level", "set", "core.outbox", "DEBUG"]) == 0
    assert cli.main(["log-level", "set", "audit", "ERROR"]) == 0
    capsys.readouterr()

    assert cli.main(["log-level", "list"]) == 0

    rows = {
        line.split()[0]: line.split()[1:]
        for line in capsys.readouterr().out.splitlines()
    }
    assert list(rows) == log_targets(build_registry(MODULES))
    default = logging.getLevelName(root_level(get_settings()))
    assert rows["users"] == [default, "LOG_LEVEL"]
    assert rows["audit"][:2] == ["ERROR", "override,"]
    assert rows["core"][:2] == ["WARNING", "override,"]
    assert rows["core.outbox"][:2] == ["DEBUG", "override,"]
    assert rows["core.cache"] == ["WARNING", "from", "core"]


def test_clear_reports_whether_something_changed(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert cli.main(["log-level", "list", "--active"]) == 0
    assert cli.main(["log-level", "set", "audit", "DEBUG"]) == 0
    assert cli.main(["log-level", "clear", "audit"]) == 0
    assert cli.main(["log-level", "clear", "audit"]) == 0

    assert capsys.readouterr().out.splitlines() == [
        "no overrides; every process logs at LOG_LEVEL",
        "OK audit DEBUG for 15m 0s",
        "OK audit back to LOG_LEVEL",
        "audit has no override",
    ]


def test_an_unknown_target_exits_with_1_and_changes_nothing(
    db: Db, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["log-level", "set", "sqlalchemy.engine", "DEBUG"]) == 1

    assert "unknown target 'sqlalchemy.engine'" in capsys.readouterr().err
    assert db.scalar("SELECT count(*) FROM audit_events") == 0


@pytest.mark.parametrize(
    "args",
    [
        ["log-level", "set", "audit", "TRACE"],
        ["log-level", "set", "audit", "DEBUG", "--ttl", "2h"],
    ],
)
def test_a_bad_level_or_ttl_is_a_usage_error(args: list[str]) -> None:
    with pytest.raises(SystemExit) as stopped:
        cli.main(args)

    assert stopped.value.code == 2


def test_without_redis_the_change_is_refused(
    db: Db, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Unlike a flag, a log level lives in Redis: no Redis, no change."""
    monkeypatch.setenv("CACHE_PORT", str(_closed_port()))
    get_settings.cache_clear()
    try:
        assert cli.main(["log-level", "set", "audit", "DEBUG"]) == 1
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()

    assert "Redis is unreachable" in capsys.readouterr().err
    assert db.scalar("SELECT count(*) FROM audit_events") == 0


def test_a_refused_command_is_not_reported_as_unreachable(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Redis answered with an error (here: the key holds another type)."""
    replace_with_string(LOG_LEVELS_KEY.encode())

    assert cli.main(["log-level", "set", "audit", "DEBUG"]) == 1

    err = capsys.readouterr().err
    assert "Redis refused a command" in err
    assert "unreachable" not in err
