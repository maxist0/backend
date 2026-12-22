"""`python -m app.cli flag ...` and `setting ...` on the real database and Redis."""

import os
import socket
import uuid
from collections.abc import Iterator
from typing import cast

import pytest
import redis as redis_sync
from fastapi import APIRouter
from redis.client import PubSub

from app import cli
from app.core import Flag, Module, RuntimeSetting
from app.core.config import get_settings
from app.core.control import CONTROL_CHANNEL, RUNTIME_CHANGED
from app.modules import MODULES
from tests.helpers import Db

PROBE = Module(
    name="notes",
    router=APIRouter(),
    flags=(Flag(name="notes.pinning", description="probe", public=True),),
    runtime_settings=(
        RuntimeSetting(
            name="notes.max_length",
            description="probe",
            default=500,
            minimum=1,
            maximum=10_000,
        ),
        RuntimeSetting(name="notes.public", description="probe", default=False),
    ),
)


@pytest.fixture(autouse=True)
def _probe_modules(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.cli._runtime.MODULES", (*MODULES, PROBE))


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
        # The confirmation of the subscribe comes first.
        data = message["data"]
        if message["type"] == "message" and isinstance(data, bytes):
            messages.append(data)


class TestFlag:
    def test_set_stores_audits_and_announces(
        self,
        db: Db,
        capsys: pytest.CaptureFixture[str],
        control_messages: PubSub,
    ) -> None:
        code = cli.main(["flag", "set", "notes.pinning", "off", "--rollout", "25"])

        assert code == 0
        assert capsys.readouterr().out == "OK notes.pinning off (rollout 25%)\n"
        row = db.one("SELECT enabled, rollout_percent FROM runtime_flags")
        assert (row["enabled"], row["rollout_percent"]) == (False, 25)
        actor = db.scalar(
            "SELECT actor_type FROM audit_events WHERE event_type = 'core.flag_changed'"
        )
        assert actor == "system"
        assert _received(control_messages) == [RUNTIME_CHANGED.encode()]

    def test_list_shows_values_defaults_and_undeclared_rows(
        self, db: Db, capsys: pytest.CaptureFixture[str]
    ) -> None:
        user = uuid.uuid4()
        assert cli.main(["flag", "set", "module.organizations.enabled", "off"]) == 0
        assert (
            cli.main(["flag", "override", "notes.pinning", "--user", str(user), "on"])
            == 0
        )
        db.execute(
            "INSERT INTO runtime_flags (name, enabled) VALUES ('gone.flag', true)"
        )
        capsys.readouterr()

        assert cli.main(["flag", "list"]) == 0

        lines = [line.split() for line in capsys.readouterr().out.splitlines()]
        assert lines == [
            ["module.notes.enabled", "on", "(default)", "kill", "switch"],
            ["module.organizations.enabled", "off", "kill", "switch"],
            ["notes.pinning", "off", "(default)", "1", "overrides,", "public"],
            ["gone.flag", "on", "not", "declared", "(ignored)"],
        ]

    def test_clear_and_override_report_whether_something_changed(
        self, db: Db, capsys: pytest.CaptureFixture[str]
    ) -> None:
        org = uuid.uuid4()

        assert cli.main(["flag", "set", "notes.pinning", "on"]) == 0
        assert cli.main(["flag", "clear", "notes.pinning"]) == 0
        assert cli.main(["flag", "clear", "notes.pinning"]) == 0
        assert (
            cli.main(["flag", "override", "notes.pinning", "--org", str(org), "off"])
            == 0
        )
        assert db.scalar("SELECT enabled FROM runtime_flag_overrides") is False
        assert (
            cli.main(["flag", "override", "notes.pinning", "--org", str(org), "clear"])
            == 0
        )
        assert (
            cli.main(["flag", "override", "notes.pinning", "--org", str(org), "clear"])
            == 0
        )

        assert capsys.readouterr().out.splitlines() == [
            "OK notes.pinning on",
            "OK notes.pinning back to its default",
            "notes.pinning was not switched",
            f"OK notes.pinning off for org {org}",
            f"OK notes.pinning override for org {org} cleared",
            f"notes.pinning has no override for org {org}",
        ]

    @pytest.mark.parametrize(
        ("args", "message"),
        [
            (
                ["flag", "set", "notes.unknown", "on"],
                "flag 'notes.unknown' is not declared",
            ),
            (
                ["flag", "set", "module.notes.enabled", "on", "--rollout", "10"],
                "takes no rollout",
            ),
            (
                ["flag", "set", "notes.pinning", "on", "--rollout", "101"],
                "between 0 and 100",
            ),
        ],
        ids=["undeclared", "kill-switch-rollout", "percent"],
    )
    def test_a_refused_change_exits_with_1_and_writes_nothing(
        self, db: Db, capsys: pytest.CaptureFixture[str], args: list[str], message: str
    ) -> None:
        assert cli.main(args) == 1

        assert message in capsys.readouterr().err
        assert db.scalar("SELECT count(*) FROM runtime_flags") == 0


def _reason_of_last(db: Db, event_type: str) -> tuple[object, object]:
    row = db.one(
        "SELECT e.details, p.reason FROM audit_events e "
        "LEFT JOIN audit_event_pii p ON p.event_id = e.id "
        "WHERE e.event_type = :t ORDER BY e.id DESC LIMIT 1",
        t=event_type,
    )
    return row["details"]["reason_category"], row["reason"]


class TestReason:
    """`--reason-category` goes into `details`, `--reason` into the client data."""

    @pytest.mark.parametrize(
        ("args", "event_type"),
        [
            (["flag", "set", "notes.pinning", "on"], "core.flag_changed"),
            (
                ["flag", "override", "notes.pinning", "--org", str(uuid.uuid4()), "on"],
                "core.flag_override_changed",
            ),
            (["setting", "set", "notes.max_length", "42"], "core.setting_changed"),
        ],
        ids=["flag", "override", "setting"],
    )
    def test_a_change_records_the_reason(
        self, db: Db, args: list[str], event_type: str
    ) -> None:
        reason = ["--reason-category", "rollout", "--reason", "for Carla's team"]

        assert cli.main([*args, *reason]) == 0

        assert _reason_of_last(db, event_type) == ("rollout", "for Carla's team")

    def test_a_reset_records_the_reason(self, db: Db) -> None:
        assert cli.main(["setting", "set", "notes.max_length", "42"]) == 0

        assert (
            cli.main(
                [
                    "setting",
                    "reset",
                    "notes.max_length",
                    "--reason-category",
                    "maintenance",
                ]
            )
            == 0
        )

        assert _reason_of_last(db, "core.setting_changed") == ("maintenance", None)


class TestSetting:
    def test_set_reads_the_declared_type_and_reset_restores_the_default(
        self, db: Db, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert cli.main(["setting", "set", "notes.max_length", "42"]) == 0
        assert cli.main(["setting", "set", "notes.public", "on"]) == 0
        rows = db.rows("SELECT name, value FROM runtime_settings ORDER BY name")
        assert [dict(row) for row in rows] == [
            {"name": "notes.max_length", "value": 42},
            {"name": "notes.public", "value": True},
        ]
        assert cli.main(["setting", "reset", "notes.max_length"]) == 0
        assert cli.main(["setting", "reset", "notes.max_length"]) == 0

        assert capsys.readouterr().out.splitlines() == [
            "OK notes.max_length = 42",
            "OK notes.public = True",
            "OK notes.max_length back to its default",
            "notes.max_length was not changed",
        ]

    def test_list_shows_values_sources_and_rules(
        self, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("RUNTIME_ORGANIZATIONS_GROUPS_MAX", "250")
        assert cli.main(["setting", "set", "notes.public", "true"]) == 0
        capsys.readouterr()

        assert cli.main(["setting", "list"]) == 0

        lines = [
            " ".join(line.split()) for line in capsys.readouterr().out.splitlines()
        ]
        assert [
            line for line in lines if line.startswith(("notes.", "organizations."))
        ] == [
            "notes.max_length 500 (code) int, min 1, max 10000",
            "notes.public True (admin) bool",
            "organizations.custom_roles_max 50 (code) int, min 1, max 1000",
            "organizations.groups_max 250 (env) int, min 1, max 10000",
            "organizations.invitation_days 7 (code) int, min 1, max 30",
            "organizations.open_invitations_max 100 (code) int, min 1, max 10000",
        ]
        assert "core.outbox_retention_hours 168 (code) int, min 24, max 8760" in lines

    def test_an_invalid_environment_value_stops_the_command(
        self, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("RUNTIME_ORGANIZATIONS_GROUPS_MAX", "999999")

        assert cli.main(["setting", "list"]) == 2

        err = capsys.readouterr().err
        assert "RUNTIME_ORGANIZATIONS_GROUPS_MAX" in err
        assert "at most 10000" in err
        assert "999999" not in err

    def test_reset_returns_to_the_environment_value(
        self, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("RUNTIME_ORGANIZATIONS_GROUPS_MAX", "250")
        assert cli.main(["setting", "set", "organizations.groups_max", "300"]) == 0
        assert cli.main(["setting", "reset", "organizations.groups_max"]) == 0
        capsys.readouterr()

        assert cli.main(["setting", "list"]) == 0

        assert "organizations.groups_max 250 (env) int, min 1, max 10000" in [
            " ".join(line.split()) for line in capsys.readouterr().out.splitlines()
        ]

    @pytest.mark.parametrize(
        ("value", "message"),
        [
            ("many", "notes.max_length takes int, not 'many'"),
            ("0", "notes.max_length must be at least 1"),
        ],
    )
    def test_a_refused_value_exits_with_1_and_writes_nothing(
        self, db: Db, capsys: pytest.CaptureFixture[str], value: str, message: str
    ) -> None:
        assert cli.main(["setting", "set", "notes.max_length", value]) == 1

        assert message in capsys.readouterr().err
        assert db.scalar("SELECT count(*) FROM runtime_settings") == 0


def _closed_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def test_without_redis_the_change_still_counts(
    db: Db, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The processes pick it up with their next periodic reload."""
    monkeypatch.setenv("CACHE_PORT", str(_closed_port()))
    get_settings.cache_clear()
    try:
        assert cli.main(["flag", "set", "notes.pinning", "on"]) == 0
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()

    assert "Redis is unreachable" in capsys.readouterr().err
    assert db.scalar("SELECT enabled FROM runtime_flags") is True
