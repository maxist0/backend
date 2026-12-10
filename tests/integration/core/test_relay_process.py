"""The relay process (`app.relay.run_relay`) against the real Postgres and Redis.

The poll interval is a minute, so a message that reaches the stream within
seconds proves that `LISTEN` woke the relay at the publisher's commit.
"""

import asyncio
import json
import socket
import time
import uuid
from collections.abc import Iterator

import pytest

from app.core import publish
from app.core.config import get_settings
from app.core.database import build_engine, close_db, create_session_factory
from app.core.tasks import TASK_STREAM
from app.relay import run_relay
from tests.helpers import redis_from_env, run_async

WAKE_UP_SECONDS = 5.0


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _stream_kwargs() -> list[dict[str, str]]:
    with redis_from_env("TASKIQ_BROKER_URL") as r:
        entries = r.xrange(TASK_STREAM) or []
    return [json.loads(fields[b"data"])["kwargs"] for _id, fields in entries if fields]


@pytest.fixture
def relay_settings(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("OUTBOX_POLL_SECONDS", "60")
    monkeypatch.setenv("RELAY_METRICS_PORT", str(_free_port()))
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.mark.usefixtures("relay_settings")
def test_a_commit_wakes_the_relay_which_sends_to_the_stream() -> None:
    token_id = str(uuid.uuid4())

    async def scenario() -> list[dict[str, str]]:
        relay = asyncio.create_task(run_relay())
        engine = build_engine(get_settings())
        factory = create_session_factory(engine)
        try:
            await asyncio.sleep(1)  # the relay connects and starts listening
            async with factory() as db:
                await publish(db, "auth.email_token_issued", token_id=token_id)
                await db.commit()
            deadline = time.monotonic() + WAKE_UP_SECONDS
            while time.monotonic() < deadline:
                sent = _stream_kwargs()
                if sent:
                    return sent
                await asyncio.sleep(0.05)
            return []
        finally:
            relay.cancel()
            await asyncio.gather(relay, return_exceptions=True)
            await close_db(engine)

    assert run_async(scenario()) == [{"token_id": token_id}]
