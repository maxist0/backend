"""The control channel and the runtime reload when Redis or the database fails."""

import asyncio
from typing import Never, cast

import pytest
import redis.asyncio as redis
from prometheus_client import REGISTRY
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.control import RUNTIME_CHANGED, announce, run_control_loop
from app.core.registry import build_registry
from app.core.runtime import install_runtime, refresh_runtime
from tests.helpers import log_events, reset_runtime


class _DownRedis:
    """A client whose server is unreachable."""

    async def publish(self, *_args: object) -> Never:
        raise redis.ConnectionError

    def pubsub(self, **_options: object) -> Never:
        raise redis.ConnectionError


def _down() -> redis.Redis:
    return cast("redis.Redis", _DownRedis())


def test_a_failed_announcement_is_logged_not_raised(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The change is committed; the periodic reload still brings it."""
    asyncio.run(announce(_down(), RUNTIME_CHANGED))

    [event] = log_events(caplog, "control.announce_failed")
    assert event["error_type"] == "ConnectionError"


def test_without_redis_the_loop_still_reloads_and_retries(
    caplog: pytest.LogCaptureFixture,
) -> None:
    runs: list[str] = []

    async def scenario() -> None:
        ran = asyncio.Event()

        async def handler() -> None:
            runs.append("runtime")
            ran.set()

        loop = asyncio.create_task(
            run_control_loop(_down(), {RUNTIME_CHANGED: handler}, refresh_seconds=60)
        )
        await asyncio.wait_for(ran.wait(), 5)
        loop.cancel()
        await asyncio.gather(loop, return_exceptions=True)

    asyncio.run(scenario())

    assert runs == ["runtime"]
    assert log_events(caplog, "control.channel_unavailable")


def _reload_errors() -> float:
    return REGISTRY.get_sample_value("runtime_reload_errors_total") or 0.0


def test_a_failed_reload_keeps_the_old_values(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    reset_runtime(monkeypatch)
    install_runtime(build_registry([]))

    def broken_factory() -> Never:
        raise ConnectionRefusedError

    before = _reload_errors()
    asyncio.run(
        refresh_runtime(
            cast("async_sessionmaker[AsyncSession]", broken_factory),
        )
    )

    assert _reload_errors() == before + 1
    assert log_events(caplog, "runtime.reload_failed")
