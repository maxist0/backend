# Transactional outbox

How background work leaves a use case: the message is written in the same transaction as the change, and a relay sends it to taskiq after the commit. Form: explanation with reference tables. The decision is [ADR 0024](adr/0024-transactional-outbox-and-inbox.md); the tables are in [database.md](database.md#schema-outbox-and-inbox-core).

## Why

Before, a service committed and then called `task.kiq(...)`. A crash between the two lost the task, and a broker failure after the commit could only be logged: a registration without its verification mail, a lock without its notice. With the outbox, the message and the change commit together or not at all. A broker outage only delays the message; the relay sends it when the broker is back.

## Publishing

```python
from app.core import publish

await publish(db, "notes.changed", note_id=str(note.id))
await db.commit()
```

- Call `publish` **before** the commit that ends the use case. A rollback drops the message with the rest.
- The topic is declared by the module in `Module.topics` and named `<module>.<event>` ([modules.md](modules.md#what-a-module-declares)). Keep it as a constant in the service and use the same constant in the `Module`.
- The keyword arguments are ids as strings, never personal data or secrets: they end up in the Redis stream and in taskiq's DEBUG log ([ADR 0010](adr/0010-token-emails-rekeyed-in-the-worker.md)).
- `publish` also sends `NOTIFY outbox`; PostgreSQL delivers it at the commit, so the relay wakes at once. It works through pgBouncer too.
- A route marked `Idempotent` that is replayed runs no service, so it publishes nothing twice.

## Subscribing

A module subscribes a task to any declared topic, its own or another module's:

```python
Subscription("notes.changed", tasks.count_words_task)
```

The relay sends one taskiq message per subscription, with the message's ids as keyword arguments and the label `outbox_message_id`. A module reacts to another module's event this way without importing it ([ADR 0019](adr/0019-default-module-set-and-layers.md)). The registry refuses a subscription to an undeclared topic.

## The relay

`python -m app.relay` (`src/app/relay.py`), one process; `run.py dev` starts it with the worker and the scheduler. It loops:

1. Send every unpublished message, in batches of `OUTBOX_BATCH_SIZE`: lock the rows (`FOR UPDATE SKIP LOCKED`), kick each subscribed task, set `published_at`, commit. A failure rolls the batch back; its messages go out again in the next round.
2. Set the gauge `outbox_oldest_unpublished_age_seconds`.
3. Wait for a `NOTIFY outbox` or `OUTBOX_POLL_SECONDS`, whichever comes first.

A failed round (database or broker down, a lost `LISTEN` connection) is logged as `relay.round_failed`, counted in `outbox_relay_errors_total` and retried after 2 s. Its metrics endpoint is `RELAY_METRICS_HOST:RELAY_METRICS_PORT`.

The `LISTEN` connection is a direct connection to PostgreSQL. pgBouncer in transaction mode cannot hold a `LISTEN`, so in a deployment with pgBouncer the relay gets a `DATABASE_URL` that points at PostgreSQL itself ([Roadmap I3](roadmap.md#i3-application-stack)). A message on a topic nobody subscribes to is marked published and logged as `outbox.no_subscriber`, so it does not block the outbox.

Two relays are safe (`SKIP LOCKED`), but one is enough; run one replica.

The same process runs the audit sealer as a second loop, every `AUDIT_SEAL_SECONDS` ([audit.md](audit.md#the-sealer)).

## Delivery guarantees

| Situation | Outcome |
|---|---|
| The publisher rolls back | no message |
| The API dies after its commit | the message waits; the relay sends it |
| The broker is down | the relay round fails; the message waits and goes out once the broker is back |
| The relay dies after a kick, before its commit | the message goes out again: a task can get it twice |
| A task fails and taskiq retries it | the retry carries the same `outbox_message_id` |

Delivery is therefore at least once, as before ([ADR 0009](adr/0009-taskiq-redis-stream-broker-and-delayed-retries.md)): every task stays idempotent.

## The inbox

For a side effect that must not happen twice, such as a mail, the task records the messages it has processed:

```python
@task(task_name="email.send_token_email", retry_on_error=True)
async def send_token_email_task(
    token_id: str,
    db: TaskDbSession = TaskiqDepends(),
    context: Context = TaskiqDepends(),
) -> None:
    if await already_processed(db, context):
        return
    await _send_token_email(db, token_id)
    await record_delivery(db, context)
```

- `already_processed` looks up `(task name, outbox message id)` in `inbox`.
- `record_delivery` inserts that row and commits, **after** the work succeeded. Recording first would skip the retry of a failed run, because the retry carries the same message id.
- A task the relay did not send (a direct `kiq`, a test) has no message id: it is never skipped and records nothing.
- Two deliveries running at the very same moment can both pass the check. The mail tasks accept that rare duplicate; a task that cannot must lock its own row.

## Cleanup

The daily task `maintenance.outbox_cleanup` (04:41 UTC) deletes published outbox rows and inbox rows older than `OUTBOX_RETENTION_HOURS` (default 7 days), in batches. Unpublished rows are never deleted. An inbox row must outlive every redelivery of its message; a week is far more than the relay's and taskiq's retries need.

## Tests

The integration tests run the real relay code after every request (`RelayAfterRequest` in `tests/helpers.py`), so a test sees the mails of a request when the request returns. `break_broker(client)` simulates an outage; `relay_now(app)` runs the relay by hand. [testing.md](testing.md#tasks-in-tests) has the details; `tests/integration/core/test_outbox.py` covers the guarantees above.

## Related

- [ADR 0024](adr/0024-transactional-outbox-and-inbox.md)
- [redis.md](redis.md): the broker and the worker
- [authentication.md → Emails](authentication.md#emails): the topics of `auth`
