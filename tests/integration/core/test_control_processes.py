"""Two operating-system processes: a change reaches the other one through Redis only.

Roadmap M0.5 acceptance (a module's log level changes in every process
within a second and reverts on time) and the second half of M0.6's (a kill
switch). The other process is `control_child.py`; it prints its state as JSON
lines whenever it changes.
"""

import functools
import json
import os
import queue
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Coroutine, Iterator
from pathlib import Path
from typing import IO, Any

import pytest

from app.core.audit import SYSTEM_ACTOR
from app.core.cache import close_redis, open_redis
from app.core.config import get_settings
from app.core.control import (
    CONTROL_CHANNEL,
    LOG_LEVELS_CHANGED,
    RUNTIME_CHANGED,
    announce,
)
from app.core.database import build_engine, close_db, create_session_factory
from app.core.log_levels import install_log_levels, set_log_level
from app.core.registry import build_registry, kill_switch_name
from app.core.runtime import clear_flag, install_runtime, set_flag
from app.modules import MODULES
from tests.helpers import redis_from_cache_env, reset_runtime, run_async

CHILD = Path(__file__).with_name("control_child.py")
BACKEND_ROOT = Path(__file__).resolve().parents[3]
STARTUP_SECONDS = 60.0
PROPAGATION_SECONDS = 1.0

type State = dict[str, object]


class Child:
    """The other process and the states it reported, in order."""

    def __init__(self, log: IO[str]) -> None:
        self.process = subprocess.Popen(
            [sys.executable, str(CHILD)],
            cwd=BACKEND_ROOT,
            env=os.environ.copy(),
            stdout=subprocess.PIPE,
            stderr=log,
            text=True,
        )
        self._states: queue.Queue[State] = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        assert self.process.stdout is not None
        for line in self.process.stdout:
            self._states.put(json.loads(line))

    def wait_for(self, condition: Callable[[State], bool], seconds: float) -> State:
        """The first reported state that meets `condition` within `seconds`."""
        deadline = time.monotonic() + seconds
        while (left := deadline - time.monotonic()) > 0:
            try:
                state = self._states.get(timeout=left)
            except queue.Empty:
                break
            if condition(state):
                return state
        raise AssertionError(f"no matching state from the child within {seconds} s")

    def stop(self) -> None:
        self.process.terminate()
        self.process.wait(timeout=10)


def _subscribers() -> int:
    with redis_from_cache_env() as r:
        [(_channel, count)] = r.pubsub_numsub(CONTROL_CHANNEL)
    return int(count)


@pytest.fixture
def child(tmp_path: Path) -> Iterator[Child]:
    """The other process, started and subscribed to the control channel."""
    with (tmp_path / "child.log").open("w", encoding="utf-8") as log:
        other = Child(log)
        try:
            other.wait_for(lambda _state: True, STARTUP_SECONDS)
            deadline = time.monotonic() + STARTUP_SECONDS
            while _subscribers() < 1:
                assert time.monotonic() < deadline, "the child never subscribed"
                time.sleep(0.05)
            yield other
        finally:
            other.stop()


def _change(
    monkeypatch: pytest.MonkeyPatch,
    change: Callable[..., Coroutine[Any, Any, object]],
) -> None:
    """Run one change from this process, as the CLI would make it."""
    reset_runtime(monkeypatch)
    monkeypatch.setattr("app.core.log_levels.state._state.notify", None)

    async def scenario() -> None:
        settings = get_settings()
        engine = build_engine(settings)
        client = await open_redis(settings)
        try:
            install_runtime(
                build_registry(MODULES),
                notify=functools.partial(announce, client, RUNTIME_CHANGED),
            )
            install_log_levels(
                notify=functools.partial(announce, client, LOG_LEVELS_CHANGED)
            )
            async with create_session_factory(engine)() as db:
                await change(db, client)
        finally:
            await close_redis(client)
            await close_db(engine)

    run_async(scenario())


def test_a_log_level_reaches_the_other_process_and_reverts_on_time(
    child: Child, monkeypatch: pytest.MonkeyPatch
) -> None:
    ttl_seconds = 2
    _change(
        monkeypatch,
        lambda db, client: set_log_level(
            db, client, "audit", "DEBUG", ttl_seconds=ttl_seconds, actor=SYSTEM_ACTOR
        ),
    )
    applied_by = time.monotonic() + PROPAGATION_SECONDS
    reverted_by = time.monotonic() + ttl_seconds + PROPAGATION_SECONDS

    child.wait_for(
        lambda state: state["level"] == "DEBUG", applied_by - time.monotonic()
    )
    child.wait_for(
        lambda state: state["level"] == "NOTSET", reverted_by - time.monotonic()
    )


def test_a_kill_switch_reaches_the_other_process_both_ways(
    child: Child, monkeypatch: pytest.MonkeyPatch
) -> None:
    flag = kill_switch_name("organizations")

    _change(
        monkeypatch,
        lambda db, _client: set_flag(db, flag, enabled=False, actor=SYSTEM_ACTOR),
    )
    child.wait_for(
        lambda state: state["organizations_enabled"] is False, PROPAGATION_SECONDS
    )

    _change(monkeypatch, lambda db, _client: clear_flag(db, flag, actor=SYSTEM_ACTOR))
    child.wait_for(
        lambda state: state["organizations_enabled"] is True, PROPAGATION_SECONDS
    )
