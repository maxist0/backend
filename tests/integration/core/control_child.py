"""A second operating-system process for `test_control_processes.py`.

It starts like the API, worker and relay do (`start_control`) with the test
containers' environment, and prints one JSON line at startup and on every
change of the level of `app.modules.audit` or the `organizations` kill switch. The
test ends it.
"""

import asyncio
import json
import logging
import sys

from app.core.cache import close_redis, open_redis
from app.core.config import get_settings
from app.core.control import start_control, stop_control
from app.core.database import build_engine, close_db, create_session_factory
from app.core.logging import setup_logging
from app.core.registry import build_registry
from app.core.runtime import module_enabled
from app.modules import MODULES

_POLL_SECONDS = 0.01


async def main() -> None:
    """Follow the control channel and report what changes."""
    settings = get_settings()
    setup_logging(settings, stream=sys.stderr)
    engine = build_engine(settings)
    client = await open_redis(settings)
    control = await start_control(
        build_registry(MODULES), create_session_factory(engine), client, settings
    )
    audit = logging.getLogger("app.modules.audit")
    last: dict[str, object] | None = None
    try:
        while True:
            state: dict[str, object] = {
                "level": logging.getLevelName(audit.level),
                "organizations_enabled": module_enabled("organizations"),
            }
            if state != last:
                sys.stdout.write(json.dumps(state) + "\n")
                sys.stdout.flush()
                last = state
            await asyncio.sleep(_POLL_SECONDS)
    finally:
        await stop_control(control)
        await close_redis(client)
        await close_db(engine)


if __name__ == "__main__":
    asyncio.run(main(), loop_factory=asyncio.SelectorEventLoop)
