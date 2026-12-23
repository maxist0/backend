"""Runtime log levels without Redis: targets, bounds, stored entries, revert."""

import argparse
import asyncio
import logging
import time
from collections.abc import Callable, Iterator
from typing import Never, cast

import pytest
import redis.asyncio as redis

from app.cli.log_level import parse_ttl
from app.core.log_levels import (
    LogLevelError,
    LogLevelOverride,
    apply_overrides,
    check_level,
    check_ttl,
    encode_override,
    log_targets,
    logger_name,
    read_overrides,
    refresh_log_levels,
    reset_log_levels,
)
from app.core.registry import build_registry
from app.core.runtime import install_runtime
from app.modules import MODULES
from tests.helpers import log_events, reset_runtime

REGISTRY = build_registry(MODULES)
AUDIT_LOGGER = "app.modules.audit"


@pytest.fixture(autouse=True)
def _no_overrides_left() -> Iterator[None]:
    """The applied levels are process-wide; no test may leave one behind."""
    yield
    reset_log_levels()


async def _until(condition: Callable[[], bool], seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        await asyncio.sleep(0.01)
    return condition()


def _override(target: str, level: str, ttl_seconds: float) -> LogLevelOverride:
    return LogLevelOverride(target, logger_name(target, REGISTRY), level, ttl_seconds)


def _level(name: str) -> int:
    return logging.getLogger(name).level


# The Redis clock of `_StoredRedis`, in Unix milliseconds.
NOW_MS = 1_765_000_000_000


class _StoredRedis:
    """The two reads of `read_overrides`, answered from a dict."""

    def __init__(self, fields: dict[bytes, bytes]) -> None:
        self._fields = fields

    async def time(self) -> tuple[int, int]:
        return NOW_MS // 1000, (NOW_MS % 1000) * 1000

    async def hgetall(self, _key: str) -> dict[bytes, bytes]:
        return self._fields


class _DownRedis:
    async def time(self) -> Never:
        raise redis.ConnectionError


class TestTargets:
    @pytest.mark.parametrize(
        ("target", "logger"),
        [
            ("audit", "app.modules.audit"),
            ("auth", "app.modules.auth"),
            ("core", "app.core"),
            ("core.outbox", "app.core.outbox"),
            ("core.log_levels", "app.core.log_levels"),
        ],
    )
    def test_a_target_names_its_logger(self, target: str, logger: str) -> None:
        assert logger_name(target, REGISTRY) == logger

    @pytest.mark.parametrize(
        "target",
        [
            # Third-party loggers log SQL parameters, URLs and task messages
            # at DEBUG; taskiq never goes below INFO.
            "taskiq",
            "sqlalchemy.engine",
            "httpx",
            "",
            "root",
            "app.modules.auth",
            "nobody",
            "core.",
            "core.nonexistent",
            "core.outbox.relay",
        ],
    )
    def test_anything_else_is_refused(self, target: str) -> None:
        with pytest.raises(LogLevelError, match="unknown target"):
            logger_name(target, REGISTRY)

    def test_every_listed_target_names_a_logger(self) -> None:
        """Modules in `MODULES` order, then `core`, then the core areas sorted."""
        targets = log_targets(REGISTRY)

        assert targets[:9] == [
            "users",
            "auth",
            "permissions",
            "organizations",
            "audit",
            "config",
            "jobs",
            "admin",
            "core",
        ]
        assert targets[9:] == sorted(targets[9:])
        assert "core.outbox" in targets
        for target in targets:
            logger_name(target, REGISTRY)

    def test_a_module_must_be_registered(self) -> None:
        with pytest.raises(LogLevelError):
            logger_name("audit", build_registry([]))


class TestBounds:
    def test_a_level_is_upper_cased(self) -> None:
        assert check_level("debug") == "DEBUG"

    @pytest.mark.parametrize("level", ["TRACE", "CRITICAL", "NOTSET", "10", ""])
    def test_other_levels_are_refused(self, level: str) -> None:
        with pytest.raises(LogLevelError, match="level must be one of"):
            check_level(level)

    @pytest.mark.parametrize("ttl", [1, 3600])
    def test_a_ttl_up_to_an_hour_passes(self, ttl: int) -> None:
        assert check_ttl(ttl) == ttl

    @pytest.mark.parametrize("ttl", [0, -1, 3601])
    def test_a_ttl_out_of_bounds_is_refused(self, ttl: int) -> None:
        with pytest.raises(LogLevelError, match="ttl must be"):
            check_ttl(ttl)

    @pytest.mark.parametrize(
        ("text", "seconds"),
        [("30s", 30), ("10m", 600), ("1h", 3600), ("60M", 3600), (" 5m ", 300)],
    )
    def test_the_cli_reads_a_ttl_with_its_unit(self, text: str, seconds: int) -> None:
        assert parse_ttl(text) == seconds

    @pytest.mark.parametrize("text", ["0s", "61m", "2h", "10", "m", "1.5m", "-5m"])
    def test_the_cli_refuses_other_ttls(self, text: str) -> None:
        with pytest.raises(argparse.ArgumentTypeError):
            parse_ttl(text)


class TestStoredEntries:
    def test_only_entries_that_fit_the_rules_are_read(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Someone with access to Redis cannot set a level without bounds."""

        def at(level: str, offset_ms: int) -> bytes:
            return encode_override(level, NOW_MS + offset_ms).encode()

        client = _StoredRedis(
            {
                b"audit": at("DEBUG", 90_000),
                b"auth": at("WARNING", 1_000),
                b"taskiq": at("DEBUG", 1_000),
                b"core": at("LOUD", 1_000),
                b"core.mail": b"DEBUG",
                b"core.tasks": b"DEBUG:soon",
                b"core.audit": at("DEBUG", 3_600_001),
                # Expired: skipped without a log.
                b"core.cache": at("DEBUG", 0),
                b"core.outbox": at("DEBUG", -5_000),
            }
        )

        overrides = asyncio.run(read_overrides(cast("redis.Redis", client), REGISTRY))

        assert overrides == [
            LogLevelOverride("audit", "app.modules.audit", "DEBUG", 90.0),
            LogLevelOverride("auth", "app.modules.auth", "WARNING", 1.0),
        ]
        invalid = log_events(caplog, "logging.invalid_override_ignored")
        assert [event["target"] for event in invalid] == [
            "taskiq",
            "core",
            "core.mail",
            "core.tasks",
        ]
        unbounded = log_events(caplog, "logging.override_without_bound_ignored")
        assert [event["target"] for event in unbounded] == ["core.audit"]

    def test_an_unreachable_redis_keeps_the_current_levels(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        reset_runtime(monkeypatch)
        install_runtime(REGISTRY)

        async def scenario() -> None:
            apply_overrides([_override("audit", "DEBUG", 60)])
            await refresh_log_levels(cast("redis.Redis", _DownRedis()))

        asyncio.run(scenario())

        assert _level(AUDIT_LOGGER) == logging.DEBUG
        [event] = log_events(caplog, "logging.overrides_unavailable")
        assert event["error_type"] == "ConnectionError"


class TestApply:
    def test_a_debug_record_of_the_module_passes_while_the_root_stays_at_info(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        async def scenario() -> None:
            apply_overrides([_override("audit", "DEBUG", 60)])

        asyncio.run(scenario())
        logging.getLogger(f"{AUDIT_LOGGER}.service").debug("probe.inside")
        logging.getLogger("app.modules.auth").debug("probe.outside")

        assert logging.getLogger().level == logging.INFO
        messages = [record.getMessage() for record in caplog.records]
        assert "probe.inside" in messages
        assert "probe.outside" not in messages

    def test_an_override_reverts_on_time_without_redis(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        async def scenario() -> bool:
            apply_overrides(
                [_override("audit", "DEBUG", 0.05), _override("auth", "ERROR", 60)]
            )
            assert _level(AUDIT_LOGGER) == logging.DEBUG
            return await _until(lambda: _level(AUDIT_LOGGER) == logging.NOTSET, 2)

        assert asyncio.run(scenario()) is True
        assert _level("app.modules.auth") == logging.ERROR
        [reverted] = log_events(caplog, "logging.level_reverted")
        assert reverted["target"] == "audit"

    def test_a_new_set_replaces_the_old_one(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        async def scenario() -> None:
            apply_overrides([_override("audit", "DEBUG", 60)])
            apply_overrides([_override("audit", "DEBUG", 59)])
            apply_overrides([_override("audit", "WARNING", 60)])
            assert _level(AUDIT_LOGGER) == logging.WARNING
            apply_overrides([])

        asyncio.run(scenario())

        assert _level(AUDIT_LOGGER) == logging.NOTSET
        # Re-reading the same level (the periodic refresh) logs nothing.
        applied = log_events(caplog, "logging.level_applied")
        assert [event["new_level"] for event in applied] == ["DEBUG", "WARNING"]
        assert len(log_events(caplog, "logging.level_reverted")) == 1
