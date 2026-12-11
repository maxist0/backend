"""The control channel on real Redis, and an app that follows a runtime change.

Roadmap M0.6 acceptance: switching a module off reaches the processes within
a second and switching it on again needs no restart. One test process holds
one runtime state, so the second process here is the app's own control loop,
which hears the change only through Redis.
"""

import asyncio
import time
from collections.abc import Awaitable, Callable

import pytest
from fastapi.testclient import TestClient

from app.core.audit import SYSTEM_ACTOR
from app.core.cache import close_redis, open_redis
from app.core.config import get_settings
from app.core.control import (
    CONTROL_CHANNEL,
    RUNTIME_CHANGED,
    announce,
    run_control_loop,
)
from app.core.registry import kill_switch_name
from app.core.runtime import clear_flag, module_enabled, set_flag
from tests.helpers import app_of, call_in_app, log_events, run_async

PROPAGATION_SECONDS = 1.0


async def _until(condition: Callable[[], bool], seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        await asyncio.sleep(0.01)
    return condition()


async def _with_loop(
    handlers: dict[str, Callable[[], Awaitable[None]]],
    scenario: Callable[[], Awaitable[None]],
    *,
    refresh_seconds: float = 60,
) -> None:
    """Run `scenario` while a control loop with `handlers` listens."""
    client = await open_redis(get_settings())
    loop = asyncio.create_task(
        run_control_loop(client, handlers, refresh_seconds=refresh_seconds)
    )
    try:
        await scenario()
    finally:
        loop.cancel()
        await asyncio.gather(loop, return_exceptions=True)
        await close_redis(client)


class TestControlLoop:
    def test_an_announcement_runs_the_handler_of_its_kind(self) -> None:
        calls: list[str] = []

        async def runtime() -> None:
            calls.append("runtime")

        async def other() -> None:
            calls.append("other")

        async def scenario() -> None:
            assert await _until(lambda: calls.count("runtime") == 1, 5)
            calls.clear()
            publisher = await open_redis(get_settings())
            try:
                await announce(publisher, RUNTIME_CHANGED)
                assert await _until(lambda: calls == ["runtime"], PROPAGATION_SECONDS)
            finally:
                await close_redis(publisher)

        run_async(_with_loop({RUNTIME_CHANGED: runtime, "other": other}, scenario))

    def test_every_handler_runs_again_after_the_refresh_interval(self) -> None:
        """A lost announcement costs at most one interval."""
        calls: list[str] = []

        async def runtime() -> None:
            calls.append("runtime")

        async def scenario() -> None:
            assert await _until(lambda: len(calls) >= 3, 5)

        run_async(_with_loop({RUNTIME_CHANGED: runtime}, scenario, refresh_seconds=0.1))

    def test_a_failing_handler_and_an_unknown_kind_do_not_end_the_loop(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        calls: list[str] = []

        async def failing() -> None:
            calls.append("failing")
            raise RuntimeError("boom")

        async def scenario() -> None:
            assert await _until(lambda: len(calls) == 1, 5)
            publisher = await open_redis(get_settings())
            try:
                await publisher.publish(CONTROL_CHANNEL, "nobody")  # pyright: ignore[reportUnknownMemberType] - redis-py leaves `**kwargs` of publish() unannotated
                await announce(publisher, RUNTIME_CHANGED)
                assert await _until(lambda: len(calls) == 2, PROPAGATION_SECONDS)
            finally:
                await close_redis(publisher)

        run_async(_with_loop({RUNTIME_CHANGED: failing}, scenario))

        assert len(log_events(caplog, "control.handler_failed")) == 2
        assert log_events(caplog, "control.unknown_kind")[0]["kind"] == "nobody"


class TestAppFollowsChanges:
    def test_a_kill_switch_takes_effect_within_a_second_and_reverts(
        self, client: TestClient
    ) -> None:
        """The app's lifespan installed the registry and its announcer."""
        factory = app_of(client).state.session_factory
        flag = kill_switch_name("audit")

        async def switch_off() -> bool:
            async with factory() as db:
                await set_flag(db, flag, enabled=False, actor=SYSTEM_ACTOR)
            return await _until(
                lambda: not module_enabled("audit"), PROPAGATION_SECONDS
            )

        async def switch_back() -> bool:
            async with factory() as db:
                await clear_flag(db, flag, actor=SYSTEM_ACTOR)
            return await _until(lambda: module_enabled("audit"), PROPAGATION_SECONDS)

        assert module_enabled("audit") is True
        assert call_in_app(client, switch_off) is True
        assert call_in_app(client, switch_back) is True
