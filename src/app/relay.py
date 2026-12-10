"""Composition root of the outbox relay: one process, `python -m app.relay`.

It sends every outbox message to the tasks subscribed to its topic
(`app.core.outbox.relay`). A `NOTIFY outbox` from a committing publisher
wakes it at once; it also checks every `OUTBOX_POLL_SECONDS`. The `LISTEN`
needs a direct connection, never one through pgBouncer in transaction mode.
See documentation/outbox.md#the-relay.
"""

import asyncio
import contextlib

import psycopg
from prometheus_client import Counter, Gauge, start_http_server
from sqlalchemy.engine import make_url
from taskiq import async_shared_broker

from app.core.config import Settings, get_settings
from app.core.database import (
    build_engine,
    close_db,
    create_session_factory,
    init_db,
)
from app.core.errors import log_unexpected_error
from app.core.logging import get_logger, setup_logging
from app.core.outbox import OUTBOX_CHANNEL, oldest_unpublished_age, relay_pending
from app.core.registry import build_registry
from app.core.tasks import build_broker
from app.modules import MODULES

logger = get_logger(__name__)

OUTBOX_LAG = Gauge(
    "outbox_oldest_unpublished_age_seconds",
    "Age of the oldest outbox message not yet sent; 0 when the outbox is empty.",
)
OUTBOX_SENT = Counter("outbox_messages_sent_total", "Outbox messages sent.")
RELAY_ERRORS = Counter(
    "outbox_relay_errors_total", "Relay rounds that failed and were retried."
)

# Wait before retrying after a failed round or a lost LISTEN connection.
RETRY_SECONDS = 2.0


def _listen_conninfo(settings: Settings) -> str:
    """The libpq URL of `DATABASE_URL` for a plain psycopg connection."""
    url = make_url(settings.DATABASE_URL).set(drivername="postgresql")
    return url.render_as_string(hide_password=False)


async def run_relay() -> None:
    """Relay until cancelled; failures are logged, counted and retried."""
    settings = get_settings()
    setup_logging(settings)
    registry = build_registry(MODULES)
    engine = build_engine(settings)
    await init_db(engine, settings)
    session_factory = create_session_factory(engine)
    broker = build_broker(settings)
    await broker.startup()
    async_shared_broker.default_broker(broker)
    start_http_server(settings.RELAY_METRICS_PORT, settings.RELAY_METRICS_HOST)
    logger.info("relay.startup", topics=sorted(registry.subscriptions))
    try:
        while True:
            try:
                async with await psycopg.AsyncConnection.connect(
                    _listen_conninfo(settings), autocommit=True
                ) as listener:
                    await listener.execute(f"LISTEN {OUTBOX_CHANNEL}")
                    while True:
                        sent = await relay_pending(
                            session_factory,
                            registry,
                            batch_size=settings.OUTBOX_BATCH_SIZE,
                        )
                        OUTBOX_SENT.inc(sent)
                        async with session_factory() as db:
                            OUTBOX_LAG.set(await oldest_unpublished_age(db))
                        # Wakes on the first NOTIFY or after the poll interval.
                        async for _ in listener.notifies(
                            timeout=settings.OUTBOX_POLL_SECONDS, stop_after=1
                        ):
                            pass
            except Exception as exc:  # noqa: BLE001 - the relay outlives a database or broker outage
                RELAY_ERRORS.inc()
                log_unexpected_error(logger, "relay.round_failed", exc)
                await asyncio.sleep(RETRY_SECONDS)
    finally:
        await broker.shutdown()
        await close_db(engine)


def main() -> None:
    """Run the relay on a SelectorEventLoop (psycopg refuses the Proactor loop)."""
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(run_relay(), loop_factory=asyncio.SelectorEventLoop)


if __name__ == "__main__":
    main()
