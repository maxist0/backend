"""Composition root of the outbox relay: one process, `python -m app.relay`.

It sends every outbox message to the tasks subscribed to its topic
(`app.core.outbox.relay`) and every task message an admin asked for
(`app.core.jobs.dispatch`). A `NOTIFY outbox` from a committing publisher
wakes it at once; it also checks every `OUTBOX_POLL_SECONDS`. The `LISTEN`
needs a direct connection, never one through pgBouncer in transaction mode.
See documentation/outbox.md#the-relay.

The same process runs the audit sealer every `AUDIT_SEAL_SECONDS`
(documentation/audit.md#the-sealer) and follows runtime flags and settings
through the control loop (documentation/runtime-config.md).
"""

import asyncio
import contextlib

import psycopg
from prometheus_client import Counter, Gauge, start_http_server
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from taskiq import async_shared_broker

from app.core.audit import oldest_unsealed_age, seal_pending
from app.core.cache import close_redis, open_redis
from app.core.config import Settings, get_settings
from app.core.control import start_control, stop_control
from app.core.database import (
    build_engine,
    close_db,
    create_session_factory,
    init_db,
)
from app.core.errors import log_unexpected_error
from app.core.jobs import relay_dispatches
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
JOB_DISPATCHES_SENT = Counter(
    "job_dispatches_sent_total", "Admin replays and task starts sent."
)
RELAY_ERRORS = Counter(
    "outbox_relay_errors_total", "Relay rounds that failed and were retried."
)

AUDIT_UNSEALED_AGE = Gauge(
    "audit_unsealed_oldest_age_seconds",
    "Age of the oldest audit event not yet chained; 0 when all are sealed.",
)
AUDIT_SEALED = Counter("audit_events_sealed_total", "Audit events chained.")
AUDIT_SEAL_ERRORS = Counter(
    "audit_seal_errors_total", "Sealer rounds that failed and were retried."
)
AUDIT_VERIFY_FAILURES = Counter(
    "audit_verify_failures_total",
    "Problems found when verifying a closed audit chain.",
)

# Wait before retrying after a failed round or a lost LISTEN connection.
RETRY_SECONDS = 2.0
# Events chained per transaction.
AUDIT_SEAL_BATCH_SIZE = 1000


def _listen_conninfo(settings: Settings) -> str:
    """The libpq URL of the application role for a plain psycopg connection."""
    url = settings.database_url().set(drivername="postgresql")
    return url.render_as_string(hide_password=False)


async def run_sealer(
    session_factory: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    """Seal audit events every `AUDIT_SEAL_SECONDS` until cancelled."""
    while True:
        try:
            report = await seal_pending(
                session_factory, batch_size=AUDIT_SEAL_BATCH_SIZE
            )
            AUDIT_SEALED.inc(report.sealed)
            AUDIT_VERIFY_FAILURES.inc(len(report.problems))
            async with session_factory() as db:
                AUDIT_UNSEALED_AGE.set(await oldest_unsealed_age(db))
        except Exception as exc:  # noqa: BLE001 - the sealer outlives a database outage
            AUDIT_SEAL_ERRORS.inc()
            log_unexpected_error(logger, "audit.seal_failed", exc)
        await asyncio.sleep(settings.AUDIT_SEAL_SECONDS)


async def run_relay() -> None:
    """Relay and seal until cancelled; failures are logged, counted and retried."""
    settings = get_settings()
    setup_logging(settings)
    registry = build_registry(MODULES)
    engine = build_engine(settings)
    await init_db(engine, settings)
    session_factory = create_session_factory(engine)
    broker = build_broker(settings)
    await broker.startup()
    async_shared_broker.default_broker(broker)
    redis_client = await open_redis(settings)
    control = await start_control(registry, session_factory, redis_client, settings)
    start_http_server(settings.RELAY_METRICS_PORT, settings.RELAY_METRICS_HOST)
    logger.info("relay.startup", topics=sorted(registry.subscriptions))
    sealer = asyncio.create_task(run_sealer(session_factory, settings))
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
                        JOB_DISPATCHES_SENT.inc(
                            await relay_dispatches(
                                session_factory, batch_size=settings.OUTBOX_BATCH_SIZE
                            )
                        )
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
        sealer.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await sealer
        await stop_control(control)
        await close_redis(redis_client)
        await broker.shutdown()
        await close_db(engine)


def main() -> None:
    """Run the relay on a SelectorEventLoop (psycopg refuses the Proactor loop)."""
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(run_relay(), loop_factory=asyncio.SelectorEventLoop)


if __name__ == "__main__":
    main()
