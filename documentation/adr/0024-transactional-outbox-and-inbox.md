---
status: accepted
date: 2026-12-10
decision-makers: project owner
---

# Transactional outbox with topics, a relay process and an inbox

Amends [ADR 0010](0010-token-emails-rekeyed-in-the-worker.md).

## Context and Problem Statement

A service committed its use case and then enqueued a taskiq task. A crash between commit and enqueue lost the task; an enqueue that failed after the commit was only logged (`auth.email_enqueue_failed`). A registration could end without its verification mail, a lock without its notice, and nothing retried them. The default module set ([ADR 0019](0019-default-module-set-and-layers.md)) also needs modules to react to each other's events without importing each other.

How does background work leave a use case without being lost, and how does one module react to another?

## Decision Drivers

* No lost work: the background work exists exactly when the change does.
* A request never fails because the broker is down.
* Modules react to each other without imports against the module order.
* At-least-once delivery stays the contract; tasks stay idempotent.
* Little machinery: PostgreSQL and taskiq, no new service.

## Considered Options

* Enqueue after the commit (status quo).
* A transactional outbox, sent by a relay process woken by `LISTEN`, with topics and an inbox.
* PostgreSQL logical decoding (CDC) into the broker.

## Decision Outcome

Chosen option: "a transactional outbox with a relay", because it makes the message part of the transaction with one table and one small process. Owner decision of 2026-12-10: the full form with topics, `LISTEN`/`NOTIFY` and an inbox.

* Core table `outbox` (id, topic, payload of ids only, created_at, published_at). `publish(db, topic, **ids)` adds a row to the caller's transaction and sends `NOTIFY outbox`, which PostgreSQL delivers at the commit.
* Modules declare their topics (`Module.topics`) and their subscriptions (`Subscription(topic, task)`, [ADR 0020](0020-module-contract-v2.md)).
* The relay `python -m app.relay` sends each unpublished message to every subscribed task with the label `outbox_message_id`, marks it published and commits, batch by batch with `FOR UPDATE SKIP LOCKED`. It waits on `LISTEN outbox` over a direct connection and polls as a fallback.
* Core table `inbox` (consumer, message id, processed_at). A task with a side effect that must not repeat checks `already_processed` first and calls `record_delivery` after it succeeded. Not before: taskiq's retry carries the same labels, so recording first would skip every retry.
* A daily task deletes published outbox rows and inbox rows after `OUTBOX_RETENTION_HOURS`.
* Every enqueue of `auth` moves to `publish`; its four mail tasks subscribe to the topics `auth.email_token_issued`, `auth.account_locked`, `auth.email_change_requested` and `auth.email_change_completed`. `auth.email_enqueue_failed` is gone.
* The relay copies a shared task's labels before adding its own: taskiq 0.13's `SharedDecoratedTask.kicker()` hands out the task's own labels dict, so `with_labels` would leave the message id on the task for every later `kiq`. A test guards it.

### Consequences

* Good, because no message is lost: a crash or a broker outage only delays it.
* Good, because a request no longer depends on the broker at all.
* Good, because modules react to each other through topics, without imports.
* Bad, because there is one more process to run and monitor (`outbox_oldest_unpublished_age_seconds`, `outbox_relay_errors_total`).
* Bad, because a message waits for the relay: up to `OUTBOX_POLL_SECONDS` if a notification is missed, a few milliseconds otherwise.
* Bad, because the relay needs a connection past pgBouncer for `LISTEN`.
* Neutral, because delivery stays at least once; the inbox removes duplicates only for tasks that use it.

## Pros and Cons of the Options

### Enqueue after the commit

* Good, because it is simple and immediate.
* Bad, because a crash or a broker failure between commit and enqueue loses the work silently.

### Logical decoding

* Good, because no table and no `publish` call.
* Bad, because it needs `wal_level=logical`, a replication slot to manage, and a consumer that understands row changes instead of events; far more machinery for the same result.

## More Information

Code: `src/app/core/outbox/`, `src/app/relay.py`. Topic page: [outbox.md](../outbox.md). Tests: `tests/integration/core/test_outbox.py`. Plan: [Roadmap M0.3](../roadmap.md#m03-transactional-outbox-and-inbox). taskiq source checked on 2026-12-10 (version in `uv.lock`): `taskiq/brokers/shared_broker.py` (`SharedDecoratedTask.kicker`), `taskiq/middlewares/smart_retry_middleware.py` (the retry keeps the message's labels).
