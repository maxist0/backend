# Redis: cache and background jobs

What the application stores in Redis, how the cache works and how background jobs are delivered, retried and scheduled. Form: explanation with reference tables. Refresh tokens and sessions are **not** in Redis; they live only in Postgres ([authentication.md](authentication.md)).

## What lives where

One Redis server, three databases:

| Database | Settings | Holds |
|---|---|---|
| db 0 | `CACHE_HOST`, `CACHE_PORT`, `CACHE_DB` (default `0`), `CACHE_PASSWORD` | The `@cached` values, the rate-limit logs (`rate_limit:<policy>:<hmac>`, sorted sets of timestamps that expire one window after their newest entry; [ADR 0013](adr/0013-rate-limiting-in-the-app-on-redis.md)) and anything you store through `RedisDep`. The `rate_limit:` prefix is reserved. The same client carries the control channel `app:control` (pub/sub, no keys; [runtime-config.md](runtime-config.md#the-control-channel)) and the runtime log levels, the hash `app:log_levels` (one field per target with its level and expiry; the key expires 1 hour after the last write) ([logging.md](logging.md#runtime-log-levels)). The `app:` prefix is reserved |
| db 1 | `TASKIQ_BROKER_URL` | The task stream `taskiq:tasks` (consumer group `taskiq`), the retry schedules (keys `taskiq_retry:*`) and the job tracking keys: worker and scheduler presence and delivery counters (`jobs:*`, [Presence](#presence)). The `jobs:` prefix is reserved |
| db 2 | `TASKIQ_RESULT_BACKEND_URL` | Task results, JSON, 1 hour TTL |

The broker's Redis must not evict keys (`maxmemory-policy noeviction`): an evicted stream entry is a lost task. `compose.dev.yaml` runs `redis:7.4` without append-only persistence; it saves an RDB snapshot so a restart does not drop queued tasks.

## Cache

`@cached(ttl, key)` and `invalidate(pattern)` from `app.core` cache the return value of an async function ([ADR 0003](adr/0003-caching-via-cached-decorator.md)). The implementation is a thin wrapper over cashews (`src/app/core/cache.py`).

```python
from app.core import cached, invalidate


@cached(ttl=300, key="profile:{user_id}")
async def load_profile(user_id: str) -> dict[str, str]: ...


async def rename(user_id: str) -> None:
    ...  # write the change, commit
    await invalidate(f"profile:{user_id}")
```

- Values are stored as **JSON**, never pickled: a value read from Redis cannot run code. A cached function returns JSON types only (`dict`, `list`, `str`, `int`, `float`, `bool`, `None`); cache `model.model_dump(mode="json")`, not a Pydantic model.
- The `key` is a template formatted with the function's arguments and must hold every argument that changes the result. A missing `{user_id}` serves one user's data to another.
- `ttl` is seconds, or a string such as `"5m"`, or a callable that reads the TTL from `get_settings()` at call time. TTLs come from `Settings`, not from literals ([AGENTS.md](../AGENTS.md#caching-and-background-jobs)).
- A mutation calls `invalidate(pattern)` (a glob, `*`) in the service.
- There is no HTTP response cache and no ETag middleware.
- No built-in route uses `@cached` today.

`RedisDep` (`Annotated[redis.Redis, Depends(get_redis)]`) gives a route or dependency the async client for direct commands. The lifespan opens the client with a ping and closes it on shutdown. The cache opens its own connection pool from the same host, port and database, bounded by `CACHE_MAX_CONNECTIONS`, and so does the rate-limit store. Unlike the cache, the rate-limit store raises on a Redis error instead of logging it per command, so `app.core.rate_limiting` can count the outage, let the request through and skip Redis for 5 s ([api.md](api.md#limits)). Eviction is the quiet failure: under `allkeys-lru` a full Redis evicts rate-limit logs and the counting starts again, without any error; the counters therefore belong on their own instance in production (README known issue 31).

## Background jobs

Background work is a taskiq task ([ADR 0009](adr/0009-taskiq-redis-stream-broker-and-delayed-retries.md), [ADR 0010](adr/0010-token-emails-rekeyed-in-the-worker.md)). A task is declared in a module's `tasks.py` and subscribed to an outbox topic; the service publishes the topic before its commit, and the outbox relay sends the task to the broker after it ([outbox.md](outbox.md)). [modules.md](modules.md#step-7-the-task) shows one. Do not use FastAPI `BackgroundTasks`.

**Processes.** The API sends nothing to the broker itself; the **outbox relay** sends the published messages. A **worker** runs tasks; the **scheduler** sends cron tasks and delayed retries. The relay also sends the replays and manual starts that an admin asked for ([outbox.md](outbox.md#admin-dispatches)). Run exactly one scheduler and one relay. `run.py dev` starts one worker, one scheduler and the relay; the Swarm stack runs them as separate services ([general-structure.md](general-structure.md#runtime-topology)). The job tracking, retry and Prometheus middlewares belong to the worker only (`app.worker`).

**Delivery is at least once.** The broker is taskiq-redis' `RedisStreamBroker` on db 1, wrapped by `ReconnectingStreamBroker` (`src/app/core/tasks.py`):

- A worker acknowledges a message after the task and its result are stored, and deletes the stream entry together with the acknowledgement, so no task arguments stay in the stream.
- A message that is not acknowledged within 10 minutes (`REDELIVERY_IDLE_MS`) goes to another worker. A task can therefore run twice, and every task is idempotent. A message delivered more than `core.task_max_deliveries` times is dead-lettered instead ([Job tracking](#job-tracking)).
- The stream is trimmed approximately at 100,000 entries.
- While Redis is unreachable, or the consumer group has vanished (`FLUSHALL`), the worker logs `taskiq.broker_unavailable` with the consecutive failures and the outage duration every few seconds, then `taskiq.broker_reconnected`, and resumes on its own. Wrong Redis credentials stop it.

**What a task may receive.** Row ids and primitives, never ORM objects, personal data or secrets: arguments are stored in Redis while queued and logged by taskiq at DEBUG (the app keeps taskiq's loggers at INFO or above). The task reads the rest from the database. A test can prove it: `assert_nothing_personal_in_redis` in `tests/helpers.py`.

**Database session.** A task takes `db: TaskDbSession = TaskiqDepends()`. Each worker process opens its own engine at startup with the API's settings (`DB_POOL_SIZE` per process) and closes it at shutdown. The API and the scheduler open none. The task's service owns the transaction.

**Database errors.** The `task` decorator replaces a database error by `TaskDatabaseError`, whose message holds only the exception types and the SQLSTATE: taskiq logs a failed task's exception and stores it as the result, and PostgreSQL messages can quote row values. Lost connections (SQLSTATE class 08, or none), deadlocks (40P01), serialization failures (40001) and admin shutdowns (57P01) become `TransientTaskDatabaseError`.

**Retries.** A task with `retry_on_error=True` that raises `TransientTaskError` (or a transient database error, or a `TimeoutError`) runs again after `TASKIQ_RETRY_DELAY_SECONDS`, at most `TASKIQ_RETRY_COUNT` times. Raise `TransientTaskError` only for errors that may pass (network, timeouts, a busy server); everything else fails at once and becomes a dead letter. Its message must hold no personal data. Mail tasks raise `mail_delivery_error(exc) from None`, which picks the transient or the permanent mail error. A delayed retry is a JSON schedule in Redis (`taskiq_retry:*` in db 1) that the scheduler sends, so **a worker without a running scheduler never retries**. Retry schedules expire after the message's deadline plus a day ([Retry schedules and the scheduler](#retry-schedules-and-the-scheduler)).

**Scheduled tasks.** A task with the label `schedule=[{"cron": "0 3 * * *"}]` runs on the scheduler. taskiq 0.13 matches cron fields against UTC, so the time is UTC on every host; do not set `cron_offset`. A periodic task must still be idempotent. Batch large deletes (one transaction per batch, `FOR UPDATE SKIP LOCKED`, no user lock), as `users.cleanup` does. The built-in scheduled tasks:

| Task name | Schedule (UTC) | Purpose |
|---|---|---|
| `maintenance.taskiq_heartbeat` | every 5 minutes | logs `taskiq.heartbeat`, so worker and scheduler liveness is visible |
| `jobs.end_expired_pauses` | every 5 minutes | ends the task pauses whose `until` has passed and audits each end ([Pauses](#pauses)) |
| `users.cleanup` | daily 03:00 | deletes ended sessions and closed email tokens after `users.cleanup_retention_days`, and MFA setups not confirmed within a day |
| `auth.cleanup` | daily 03:00 | deletes login challenges that expired or were used |
| `organizations.cleanup_invitations` | daily 03:30 | deletes invitations that ended or expired more than 30 days ago ([organizations.md](organizations.md#cleanup)) |
| `maintenance.audit_retention` | daily 04:23 | deletes old audit chains and client data ([audit.md](audit.md)) |
| `maintenance.idempotency_cleanup` | hourly at :23 | deletes expired idempotency keys ([database.md](database.md#schema-idempotency_keys-core)) |
| `maintenance.outbox_cleanup` | daily 04:41 | deletes sent outbox rows and old inbox rows ([outbox.md](outbox.md#cleanup)) |
| `maintenance.jobs_cleanup` | daily 04:53 | deletes old run records, sent dispatches and dead letters ([Job tracking](#job-tracking)) |

**Seeing and acting on the work.** The admin pages of the module `jobs` show the queue, the runs, the dead letters, the schedules and the tasks, and an admin can replay, pause and start tasks there, each change with a step-up, a reason and an audit event ([Job tracking](#job-tracking)).

**Worker metrics.** The worker serves its own Prometheus endpoint; see [monitoring.md](monitoring.md#worker-metrics).

## Job tracking

The worker records every run and every message that failed for good; the module `jobs` shows them in the admin panel and acts on them ([ADR 0035](adr/0035-job-tracking-dead-letters-and-the-jobs-module.md)). The mechanism is core (`app.core.jobs`); the tables are in [database.md](database.md#schema-job-tracking-core). Form: explanation with reference tables.

### Run records

`JobTrackingMiddleware` (`src/app/core/jobs/tracking.py`) exists in the worker only and is registered **before** the retry and Prometheus middlewares, so its `post_execute` sees the final result of a run. After each run it writes one `job_runs` row in its own short session, so a rollback of the task does not lose the record. A failure of the middleware itself is logged (`jobs.track_failed`, `jobs.record_failed`) and never changes the task's outcome. A row holds the task id, name, module, status, attempt, delivery, outbox message id, request id, worker, times, duration, the exception's class name and an optional summary; never the arguments and never an error message.

| Status | The run | Dead letter |
|---|---|---|
| `succeeded` | returned | no |
| `retrying` | failed with a transient error; the retry middleware scheduled a retry | no |
| `failed` | raised an error that is not retried, or the last retry failed | yes |
| `timed_out` | ran past its `timeout` label and is not retried again | yes |
| `skipped_disabled` | its module's kill switch is off ([runtime-config.md](runtime-config.md#kill-switches)) | no |
| `skipped_paused` | its task is paused ([Pauses](#pauses)) | no |
| `dead_lettered` | was not run: more than `core.task_max_deliveries` deliveries, or past its deadline | yes |

The task id is taskiq's message id. A retry keeps it, so the attempts of one message share it (`attempt` counts from 1); a replay is a new message with a new id.

**Summary.** A task may return a `dict[str, int]` of counts (`{"sessions_deleted": 12}`). The middleware stores it in `job_runs.summary` for a succeeded run; any other return value is dropped, and so is a dict with more than 32 entries, a non-integer value or a boolean. The cleanup tasks (`users.cleanup`, `auth.cleanup`, `organizations.cleanup_invitations` and the `maintenance.*` ones) return their counters and take `dry_run: bool = False`: a dry run executes the deletes in one transaction that it rolls back and returns the counts, with `dry_run` as `0` or `1`.

**Request id.** The message's label `request_id` (from the outbox, see [outbox.md](outbox.md#publishing)) is bound into the task's log context for the run and stored in `job_runs.request_id`, so a log search for the request finds the task's lines.

**Retention.** `core.job_run_retention_days` (default 30, `1..365`): `maintenance.jobs_cleanup` deletes older rows daily.

### Dead letters

A message becomes a `dead_letters` row, and is acknowledged, when it fails for good:

| Reason | When |
|---|---|
| `failed` | the task raised an error that is not retried (not transient, or the task has no `retry_on_error`) |
| `retries_exhausted` | a transient error on a task with `retry_on_error`, after `TASKIQ_RETRY_COUNT` retries |
| `delivery_cap` | the attempt was delivered more than `core.task_max_deliveries` times (default 5, `2..50`) |
| `expired` | the run started after the message's deadline |

The row keeps the task name, the keyword arguments (ids and primitives only, [ADR 0010](adr/0010-token-emails-rekeyed-in-the-worker.md)), the labels `outbox_message_id`, `request_id` and `job_deadline`, the reason, the exception's class name and the attempt count. Its status is `open`, `replayed` or `discarded`. The admin replays or discards it; a replay keeps the outbox message id ([outbox.md](outbox.md#admin-dispatches)). The counter `tasks_dead_lettered_total{task_name,reason}` counts them ([monitoring.md](monitoring.md#worker-metrics)). Retention `core.dead_letter_retention_days` (default 90, `7..365`), open and resolved alike, because the arguments can name users.

**Delivery cap.** Before each run the middleware increments `jobs:deliveries:<task id>:<retry number>` in the broker's Redis (`INCR`, expiry 24 hours, in one transaction). Each attempt counts its own deliveries, because a retry keeps the task id. A worker that dies on a message gets it again after 10 minutes; once the count passes the cap, the message is dead-lettered instead of run, which ends a crash loop. If Redis cannot be reached the delivery is not counted and the cap does not apply to it.

**The run gate.** A middleware cannot cancel a run, so the decision is made there and enforced in the `task()` wrapper: `pre_execute` stores a `RunGate` in a `ContextVar`, and the wrapper returns `None` without running the task when the gate says skip. This works because taskiq 0.13 awaits `pre_execute`, the task and `post_execute` in one coroutine (`receiver.py`, `callback`); `TestMiddlewareInTheWorkerOrder` in `tests/unit/core/test_jobs.py` runs the middlewares through taskiq's receiver to guard it, and a taskiq upgrade must re-check it. The order of the checks: delivery cap, deadline, then a pause (which a "run now" passes). A skipped message is acknowledged like a finished one. The kill switch of a module is checked by the same wrapper and is recorded as `skipped_disabled`.

### Timeouts and deadlines

- **Timeout.** Every task gets the label `timeout=300` (seconds) unless it sets its own; taskiq wraps the run in `anyio.fail_after`. A `TimeoutError` counts as a transient error, so a task with `retry_on_error=True` runs again after a timeout. This is any `TimeoutError` that escapes the task, also one from a library. `build_registry` refuses a module task whose `timeout` is missing, not above 0 or at or above 600 s (`REDELIVERY_IDLE_MS`): a longer run would be handed to a second worker while the first still runs it.
- **Deadline.** Every task gets the label `max_age_seconds=86400` unless it sets its own (a positive number, checked by `build_registry`). The relay adds the label `job_deadline` (Unix time, send time plus `max_age_seconds`) when it sends an outbox message or an admin dispatch; a run that starts after it is dead-lettered as `expired`. A cron run sent by the scheduler and a direct `kiq()` carry no deadline.

### Retry schedules and the scheduler

`build_retry_source` returns `OverdueListScheduleSource` (`src/app/core/tasks.py`), a subclass of taskiq-redis' `ListRedisScheduleSource`:

- **Expiry.** The keys of each retry schedule expire after the message's deadline plus 24 hours (`retry_schedule_ttl`; for a message without a deadline, from now plus `max_age_seconds`). A late retry still reaches a worker within that grace period and is dead-lettered as `expired`; after it, Redis forgets the schedule.
- **Overdue schedules.** On every schedule update (about once a minute) the source stores each one-off schedule whose time key lies before the previous minute again under a new schedule id and logs `taskiq.retry_schedule_renewed`. The cause: taskiq's `SchedulerLoop` remembers the id of every one-off schedule it handled (`time_tasks_last_run`, `cli/scheduler/run.py`) and never sends that id again while the source still returns it, so a send that failed was lost until the scheduler restarted. taskiq-redis itself returns past one-off schedules on every `get_schedules` (unless `skip_past_schedules`); the loop's memory is what drops them. A schedule that was sent is deleted by `post_send`, so only unsent ones come back. A renewed retry without a deadline label (one the relay did not send, such as a cron task's retry) gets one at its first renewal (`renewed_schedule`), so its keys' expiry stops moving and a retry that is never sent expires instead of being renewed every minute.

### Presence

| Key (broker's Redis) | Written | Expires | Holds |
|---|---|---|---|
| `jobs:workers:<host>:<pid>:<suffix>` | by each worker process every 10 s, from `WORKER_STARTUP`; deleted at `WORKER_SHUTDOWN` | 30 s | host, pid, version, start time, the running tasks (name and start), counters processed and failed |
| `jobs:scheduler:<host>:<pid>` | by the scheduler on every schedule update | 180 s | the instance id and the time of the last update |
| `jobs:deliveries:<task id>:<retry number>` | by the worker before each run | 24 h | the delivery count |

A killed worker disappears within 30 s. Two live `jobs:scheduler:*` keys show as a warning in the admin overview: [ADR 0009](adr/0009-taskiq-redis-stream-broker-and-delayed-retries.md) requires exactly one scheduler. `read_queue_state` (`src/app/core/jobs/presence.py`) reads these keys with `XLEN`, `XPENDING` (in flight, oldest idle) and the retry schedules (how many wait, when the next is due). The API opens a client on `TASKIQ_BROKER_URL` in its lifespan (`StateRedis`, with the broker's socket timeouts); it connects on first use, so a down broker Redis affects only what reads it: the overview answers 200 with `state_available: false` and `queue`, `workers` and `scheduler` set to `null`, and still shows the parts that come from PostgreSQL (outbox, open dead letters, failure rate, throughput).

### Pauses

A cron task is paused by a `job_pauses` row, optionally with an end (`until`). Every process holds a snapshot of the pauses, loaded at startup and reloaded on the control channel kind `jobs_pauses` ([runtime-config.md](runtime-config.md#the-control-channel)); `is_paused` ignores a pause whose `until` has passed. The worker skips a paused task's run as `skipped_paused` (logged at INFO as `task.skipped`). A message with the label `job_force` ("run now") passes a pause, and only a pause. The module cron `jobs.end_expired_pauses` runs every 5 minutes, deletes the expired pauses and records `jobs.schedule_resumed` with the system as actor and `expired: true`; that task cannot be paused itself.

## Inspecting Redis in development

With the dev compose project (the container name depends on the project name; `compose exec` finds it):

```bash
docker compose -f compose.dev.yaml exec redis redis-cli -n 1 XLEN taskiq:tasks     # queued messages
docker compose -f compose.dev.yaml exec redis redis-cli -n 1 --scan --pattern 'taskiq_retry:*'
docker compose -f compose.dev.yaml exec redis redis-cli -n 1 --scan --pattern 'jobs:*'   # presence and delivery counters
docker compose -f compose.dev.yaml exec redis redis-cli -n 0 --scan                 # cache keys
```

Never run `FLUSHALL` against a shared Redis. The integration tests flush their own Testcontainers Redis before each test.

## Related

- Configuration: [README → Configuration](../README.md#configuration).
- Why a stream and not a list: [ADR 0009](adr/0009-taskiq-redis-stream-broker-and-delayed-retries.md).
- Run records, dead letters and the admin plane: [ADR 0035](adr/0035-job-tracking-dead-letters-and-the-jobs-module.md).
