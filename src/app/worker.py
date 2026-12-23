"""Composition root of the taskiq worker and scheduler.

    taskiq worker app.worker:broker
    taskiq scheduler app.worker:scheduler
    python -m app.worker        # one worker process on a SelectorEventLoop

Importing this module builds the broker from `get_settings()` (so
`ENVIRONMENT` must be set) and makes it the default broker of the shared
tasks. Importing `app.modules` registers every module's tasks
(`Module.tasks`); the core's own tasks come with `app.core`. Logging, the
task database, the runtime flags (with their control loop) and the worker's
presence are set up per worker process in the `WORKER_STARTUP` hooks, not
here.

The worker broker carries the job tracking, retry and Prometheus
middlewares; the API builds its own broker without them.
`python -m app.worker` exists for Windows, where the `taskiq worker` CLI
runs on the ProactorEventLoop that psycopg cannot use.
"""

import asyncio
import contextlib
import os
import tempfile
from pathlib import Path

from taskiq import AcknowledgeType, TaskiqEvents, TaskiqState, async_shared_broker
from taskiq.api import run_receiver_task

# prometheus_client decides once, when it is first imported, whether metric
# values live in memory or in files of PROMETHEUS_MULTIPROC_DIR. The taskiq
# metrics server reads only those files (one per worker process), so the
# directory must be set before `app.modules` imports prometheus_client.
# taskiq imports prometheus_client only inside its middleware, so the taskiq
# imports above are safe.
METRICS_DIR = Path(
    os.environ.setdefault(
        "PROMETHEUS_MULTIPROC_DIR",
        str(Path(tempfile.gettempdir()) / "taskiq-metrics"),
    )
)
METRICS_DIR.mkdir(parents=True, exist_ok=True)

from app.core import get_settings  # noqa: E402 - after PROMETHEUS_MULTIPROC_DIR
from app.core.cache import close_redis, open_redis  # noqa: E402 - after PROMETHEUS_MULTIPROC_DIR
from app.core.control import start_control, stop_control  # noqa: E402 - after PROMETHEUS_MULTIPROC_DIR
from app.core.jobs import (  # noqa: E402 - after PROMETHEUS_MULTIPROC_DIR
    JobTrackingMiddleware,
    WorkerPresence,
    open_state_redis,
    run_presence_loop,
    stop_presence,
)
from app.core.registry import build_registry  # noqa: E402 - after PROMETHEUS_MULTIPROC_DIR
from app.core.tasks import (  # noqa: E402 - after PROMETHEUS_MULTIPROC_DIR
    build_retry_source,
    build_scheduler,
    build_worker_broker,
    task_session_factory,
)
from app.modules import MODULES  # noqa: E402 - after the env var; registers every module's tasks

_STATE_CONTROL_REDIS = "control_redis"
_STATE_CONTROL_TASK = "control_task"
_STATE_PRESENCE_TASK = "presence_task"


async def start_worker_control(state: TaskiqState) -> None:
    """Load runtime flags and follow their changes in a worker (`WORKER_STARTUP`).

    Runs after `open_task_db`, which registered its hook first.
    """
    settings = get_settings()
    client = await open_redis(settings)
    try:
        state[_STATE_CONTROL_TASK] = await start_control(
            registry, task_session_factory(state), client, settings
        )
    except BaseException:
        await close_redis(client)
        raise
    state[_STATE_CONTROL_REDIS] = client


async def stop_worker_control(state: TaskiqState) -> None:
    """Stop the control loop and close its Redis client (`WORKER_SHUTDOWN`)."""
    task = state.pop(_STATE_CONTROL_TASK, None)
    if task is not None:
        await stop_control(task)
    client = state.pop(_STATE_CONTROL_REDIS, None)
    if client is not None:
        await close_redis(client)


async def start_worker_presence(state: TaskiqState) -> None:
    """Write this process's presence and count deliveries (`WORKER_STARTUP`)."""
    presence.start(open_state_redis(get_settings()))
    state[_STATE_PRESENCE_TASK] = asyncio.create_task(
        run_presence_loop(presence), name="worker-presence"
    )


async def stop_worker_presence(state: TaskiqState) -> None:
    """Delete the presence key and close the client (`WORKER_SHUTDOWN`)."""
    task = state.pop(_STATE_PRESENCE_TASK, None)
    if task is not None:
        await stop_presence(presence, task)
    if presence.client is not None:
        await presence.client.aclose()
        presence.client = None


# The same checks as the API's: a broken module declaration stops the worker.
registry = build_registry(MODULES)
_settings = get_settings()
presence = WorkerPresence(version=_settings.APP_VERSION)
retry_source = build_retry_source(_settings)
broker = build_worker_broker(
    _settings,
    retry_source,
    METRICS_DIR,
    tracking=JobTrackingMiddleware(registry, presence),
)
broker.add_event_handler(TaskiqEvents.WORKER_STARTUP, start_worker_control)
broker.add_event_handler(TaskiqEvents.WORKER_STARTUP, start_worker_presence)
broker.add_event_handler(TaskiqEvents.WORKER_SHUTDOWN, stop_worker_presence)
broker.add_event_handler(TaskiqEvents.WORKER_SHUTDOWN, stop_worker_control)
async_shared_broker.default_broker(broker)
scheduler = build_scheduler(broker, retry_source)

__all__ = ["broker", "main", "registry", "retry_source", "scheduler"]


async def run_worker() -> None:
    """Run one receiver until cancelled, with broker startup and shutdown."""
    # Set before startup: it selects the WORKER_STARTUP hooks (logging) and
    # lets the Prometheus middleware start its metrics server.
    broker.is_worker_process = True
    await broker.startup()
    try:
        # The same acknowledgement as the CLI default: after the result is
        # stored, so a crash before that redelivers the message.
        await run_receiver_task(broker, ack_time=AcknowledgeType.WHEN_SAVED)
    finally:
        await broker.shutdown()


def main() -> None:
    """Run one worker process on a SelectorEventLoop.

    psycopg's async connections refuse Windows' default ProactorEventLoop;
    the selector loop works on every platform.
    """
    asyncio.run(run_worker(), loop_factory=asyncio.SelectorEventLoop)


if __name__ == "__main__":
    # Ctrl+C reaches every process of the console; asyncio.run has already
    # cancelled the receiver and shut the broker down.
    with contextlib.suppress(KeyboardInterrupt):
        main()
