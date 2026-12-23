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
- `publish` stores the request id of the log context in `outbox.request_id` (empty outside a request). The relay sends it as the label `request_id`; the task binds it into its log context and the run record keeps it ([redis.md → Job tracking](redis.md#run-records)), so a request, its message and its task runs share one id.
- A route marked `Idempotent` that is replayed runs no service, so it publishes nothing twice.

## Subscribing

A module subscribes a task to any declared topic, its own or another module's:

```python
Subscription("notes.changed", tasks.count_words_task)
```

The relay sends one taskiq message per subscription, with the message's ids as keyword arguments and the labels `outbox_message_id`, `request_id` (if the message has one) and `job_deadline`. A module reacts to another module's event this way without importing it ([ADR 0019](adr/0019-default-module-set-and-layers.md)). The registry refuses a subscription to an undeclared topic.

## The relay

`python -m app.relay` (`src/app/relay.py`), one process; `run.py dev` starts it with the worker and the scheduler. It loops:

1. Send every unpublished message, in batches of `OUTBOX_BATCH_SIZE`: lock the rows (`FOR UPDATE SKIP LOCKED`), kick each subscribed task, set `published_at`, commit. A failure rolls the batch back; its messages go out again in the next round.
2. Send every pending admin dispatch the same way ([Admin dispatches](#admin-dispatches)).
3. Set the gauge `outbox_oldest_unpublished_age_seconds`.
4. Wait for a `NOTIFY outbox` or `OUTBOX_POLL_SECONDS`, whichever comes first.

A failed round (database or broker down, a lost `LISTEN` connection) is logged as `relay.round_failed`, counted in `outbox_relay_errors_total` and retried after 2 s. Its metrics endpoint is `RELAY_METRICS_HOST:RELAY_METRICS_PORT`.

The `LISTEN` connection is a direct connection to PostgreSQL. pgBouncer in transaction mode cannot hold a `LISTEN`, so in a deployment with pgBouncer the relay gets a `DB_HOST` that points at PostgreSQL itself ([Roadmap I3](roadmap.md#i3-application-stack)). A message on a topic nobody subscribes to is marked published and logged as `outbox.no_subscriber`, so it does not block the outbox.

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
| A task fails for good, or its message is delivered too often or too late | a dead letter ([redis.md → Dead letters](redis.md#dead-letters)); an admin can replay it with the same `outbox_message_id` |

Delivery is therefore at least once, as before ([ADR 0009](adr/0009-taskiq-redis-stream-broker-and-delayed-retries.md)): every task stays idempotent.

## Admin dispatches

A replay of a dead letter, a "run now" of a cron task and a manual start of an `AdminJob` are task messages that an admin asked for ([redis.md → Job tracking](redis.md#job-tracking), [ADR 0035](adr/0035-job-tracking-dead-letters-and-the-jobs-module.md)). They follow the outbox pattern in their own table, `job_dispatches`, and **not** as an outbox topic: topics are declared by modules, the registry builds the subscriptions only from them, and the core cannot subscribe a task of its own.

```python
from app.core import DispatchKind, dispatch_task

await dispatch_task(db, DispatchKind.MANUAL, "notes.rebuild_index", {"note_id": "..."}, actor_id=admin.id)
await db.commit()
```

- `dispatch_task` writes the row and sends `NOTIFY outbox` in the caller's transaction; the caller commits. The `jobs` module is its only caller today. It raises `LookupError` for a task name this process has not imported.
- The relay sends the pending rows after the commit, in the same loop and right after the outbox messages: `relay_dispatches` locks them (`FOR UPDATE SKIP LOCKED`), kicks the task with the row's labels and sets `dispatched_at`. A failed batch rolls back and goes out again, so a dispatch, like a message, is delivered at least once. A row for a task that no longer exists is marked sent and logged (`jobs.dispatch_unknown_task`). The counter `job_dispatches_sent_total` counts the rows sent.
- **Kinds.** `replay` carries the dead letter's labels `outbox_message_id` and `request_id`, so the replayed message keeps its outbox message id and the inbox still drops a message that did succeed after all ([The inbox](#the-inbox)). `run_now` adds the label `job_force`, which passes a pause of the task. `manual` starts an `AdminJob`. Every dispatch also carries the label `job_dispatch_id` (the row's id), which the worker stores in `job_runs.dispatch_id`, so the admin and the audit trail can link a dispatch to its runs.
- The relay gives every dispatch a fresh deadline (`job_deadline`, from the task's `max_age_seconds`), so a replay of an old dead letter does not expire at once.
- The request id of the admin's request travels as the label `request_id`, unless the replay brings the original's.
- The arguments are ids and primitives, like every task's. The dispatch rows are deleted after `core.job_run_retention_days` once they are sent.

## The inbox

For a side effect that must not happen twice, such as a mail, the task records the messages it has processed:

```python
@task(task_name="auth.send_token_email", retry_on_error=True)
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

The daily task `maintenance.outbox_cleanup` (04:41 UTC) deletes published outbox rows and inbox rows older than `core.outbox_retention_hours` (default 7 days), in batches. Unpublished rows are never deleted. An inbox row must outlive every redelivery of its message; a week is far more than the relay's and taskiq's retries need. The sent `job_dispatches` rows go with the daily `maintenance.jobs_cleanup`.

## Tests

The integration tests run the real relay code after every request (`RelayAfterRequest` in `tests/helpers.py`), so a test sees the mails of a request when the request returns. `break_broker(client)` simulates an outage; `relay_now(app)` runs the relay by hand. [testing.md](testing.md#tasks-in-tests) has the details; `tests/integration/core/test_outbox.py` covers the guarantees above.

## Related

- [ADR 0024](adr/0024-transactional-outbox-and-inbox.md)
- [redis.md](redis.md): the broker and the worker; [job tracking and dead letters](redis.md#job-tracking)
- [ADR 0035](adr/0035-job-tracking-dead-letters-and-the-jobs-module.md): why dispatches are a table and not a topic
- [authentication.md → Emails](authentication.md#emails): the topics of `auth`
