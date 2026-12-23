---
status: accepted
date: 2026-12-22
decision-makers: project owner
---

# Job tracking, a dead-letter queue and the `jobs` admin module, on taskiq

Extends [ADR 0009](0009-taskiq-redis-stream-broker-and-delayed-retries.md) (taskiq on a Redis stream), [ADR 0024](0024-transactional-outbox-and-inbox.md) (outbox and inbox) and the module contract of [ADR 0020](0020-module-contract-v2.md). Roadmap M2.1. Built on 2026-12-22; the differences between this text and the code are in the [amendment](#amendment-2026-12-22-as-built).

## Context and Problem Statement

taskiq 0.13.0 and taskiq-redis 1.2.4 run the background work reliably (at-least-once delivery, delayed retries), but an operator sees nothing of it and cannot act on it:

* There is no dead-letter queue and no delivery cap. A message whose worker dies on every attempt is redelivered every 10 minutes without end (README known issue 21).
* When the scheduler fails to send a due retry, it does not try again until it restarts: `ListRedisScheduleSource.get_schedules` reads overdue one-off schedules only on its first run (known issue 22). That was the assumption when this record was written; the actual cause is taskiq's scheduler loop (see the amendment).
* Retry schedules never expire; after a scheduler outage every overdue one runs, however late (known issue 24).
* No task has a timeout: a hung run holds a worker slot until the message is redelivered after 10 minutes.
* There is no run history, no view of the queue, the workers or the scheduler, no way to pause a cron task and no manual start. The `AdminJob` declaration of the module contract exists but nothing reads it.

The owner asked on 2026-12-22 whether another task platform would fit better.

## Decision Drivers

* Keep what is built and tested: the reconnecting stream broker, the outbox relay, the kill-switch gate, the task database session and the database error mapping.
* No new dependency and no new service.
* An operator can see every run, recover every message that failed for good, and act on schedules, with permissions, step-up and an audit trail like every other admin page.
* No personal data in run records or logs; task arguments hold ids only ([ADR 0010](0010-token-emails-rekeyed-in-the-worker.md)).
* The core never imports a module: the mechanism is core, the admin API is a module, as for the audit trail.

## Considered Options

* Stay on taskiq and add tracking, dead letters and an admin module.
* Another Redis-based library (Dramatiq, SAQ, streaq, Celery).
* A PostgreSQL-based queue (Procrastinate, PgQueuer).

## Decision Outcome

Chosen option: "Stay on taskiq", because the gap is one worker middleware, three tables and an admin module, while every alternative means rebuilding what works.

### Core: `app.core.jobs`

* **Run tracking.** A worker-only middleware (next to the retry and Prometheus middlewares) counts each delivery before the run and, after it, writes one row to `job_runs` in its own short session, so a task's rollback does not lose the record. Columns: task id (taskiq's message id, kept across retries: `smart_retry_middleware.py`, `with_task_id`), task name, module, status (`succeeded`, `failed`, `retrying`, `timed_out`, `skipped_disabled`, `skipped_paused`, `dead_lettered`), attempt, delivery, outbox message id, request id, worker id, start, end, duration, error type and an optional summary. Never arguments, never error messages.
* **Summary.** A task may return a `dict[str, int]` (counts such as `deleted_sessions`); the middleware stores it in `job_runs.summary`. Any other return value is not stored. Cleanup tasks get a `dry_run` parameter that counts without deleting.
* **Dead letters.** A message goes to `dead_letters` and is acknowledged when it fails for good: `failed` (a non-transient error), `retries_exhausted`, `delivery_cap` (more than `core.task_max_deliveries` deliveries, default 5, counted per task id in the state Redis with an expiry) or `expired` (past its deadline). The row keeps the task name, the arguments (ids and primitives only), the outbox message id, the reason, the error type and the attempt count; status `open`, `replayed` or `discarded`. A middleware cannot cancel a run, so the delivery cap and the deadline are enforced by the existing gate in the `task()` wrapper, set through a context variable by the middleware (*to verify*: the middleware's `pre_execute` and the run share one context in taskiq 0.13's receiver).
* **Dispatch.** A replay, a "run now" and a manual start are outbox messages on the core topic `core.job_dispatch`, published in the transaction of the admin action; a core task reads the request and enqueues the target task. A replay keeps the original outbox message id, so the inbox still deduplicates a message that did succeed after all. No service calls `kiq()`.
* **Deadlines.** The relay sets a deadline label from the task's `max_age_seconds` label (with a core default) when it first enqueues a message; a run past it is dead-lettered as `expired`. Retry schedule keys get an expiry past the deadline (known issue 24).
* **Overdue retries.** A subclass of `ListRedisScheduleSource` reads overdue one-off schedules on every tick, not only the first (known issue 22).
* **Timeouts.** Every task gets a default timeout through taskiq's own `timeout` label (`receiver.py`); `build_registry` refuses one at or above the redelivery idle time (10 minutes). A timeout counts as a transient error.
* **Presence.** Each worker process writes a presence key every 10 s with a 30 s expiry (host, pid, version, start, running tasks, counters); the scheduler writes one with an instance id and its last tick. Two scheduler ids at once show as a warning: ADR 0009 requires exactly one.
* **Pauses.** A core table `job_pauses` (task name, reason, until, actor) is read through the runtime control loop of [ADR 0029](0029-runtime-flags-settings-and-kill-switches.md); the gate skips a paused cron task's run as `skipped_paused`. A pause may end on its own at `until`. A "run now" passes the pause.
* **Request id.** The outbox gets a `request_id` column, filled from the request context by `publish`; the relay passes it as a label and the task's log context and `job_runs` carry it.
* **Retention.** Runtime settings `core.job_run_retention_days` (default 30) and `core.dead_letter_retention_days` (default 90, open and resolved alike, because the arguments name users); a daily cleanup deletes in batches.
* **Metrics.** `tasks_dead_lettered_total{task_name,reason}` in the worker.

### Module contract

* `AdminNavItem` gets an optional `badge`: the path of a module admin route that answers `{count, tone}`. The admin shell polls each visible badge every 60 s with the entry's permission. `jobs` uses it for open dead letters.
* `AdminJob` is used as declared: task, params model, permission, label key.

### Module `jobs`

* Registered after `config`, before `admin`. Admin API under `/api/v1/admin/jobs`: overview, runs (cursor pages, filters), the attempts of one task id, dead letters (detail, replay, bulk replay per task with an upper bound, discard), schedules (pause, resume, run now), the task catalogue with figures, the declared `AdminJob`s and their start.
* Permissions: `jobs:job.read` for `admin` and `support`; `jobs:job.manage` for `admin` only, sensitive (step-up) and with a reason ([audit.md → Reasons](../audit.md#reasons)).
* Every change is audited: `jobs.dead_letter_replayed`, `jobs.dead_letter_discarded`, `jobs.schedule_paused`, `jobs.schedule_resumed` (also when a pause ends on its own, with the system as actor), `jobs.schedule_run_requested`, `jobs.job_started`. What the system does by itself (a message dead-lettered) is recorded in `job_runs` and `dead_letters`, not in the audit trail.
* One admin page per view, each a sidebar entry under "Jobs": overview, runs, dead letters, schedules, manual starts, tasks. No tabs.
* The pages refresh by polling (overview 5 s, tables 15 s, only while visible). Server push was weighed and deferred: `EventSource` sends no `Authorization` header, admin tokens are short-lived, and push needs a pub/sub fan-out to every API replica. The live log tail (M2.x) will need that infrastructure; the `jobs` endpoints can move to push then without a change of contract.
* Not offered: purging the stream, editing arguments, starting a task that is not an `AdminJob` or a cron task, priorities or several queues. The `taskiq-dashboard` service is removed.

### Consequences

* Good, because known issues 21, 22 and 24 close, and a crash loop ends in a dead letter after a bounded number of deliveries.
* Good, because every run and every recovery is visible and every operator action is audited, without a new dependency or service.
* Good, because replays and manual starts go through the outbox like all other background work.
* Bad, because each run costs one insert, and every delivery one Redis increment. At the expected volume (mails and a few cron tasks) this is small; the retention bounds the table.
* Bad, because the core grows by a package, three tables, an outbox column and a contract field, and the middleware depends on taskiq internals (the shared message id across retries, the receiver's context). Version upgrades of taskiq must re-check them; tests guard both.
* Neutral, because dead letters keep task arguments for up to 90 days; they are ids only, and an erased user's ids resolve to nothing.

## Pros and Cons of the Options

### Another Redis-based library

* Good, because some bring a web UI or a simple dead-letter list.
* Bad, because none brings what the admin plane needs (permissions, step-up, audit, history in PostgreSQL), so the admin work stays, and everything around the broker is rebuilt.

### A PostgreSQL-based queue

* Good, because enqueueing becomes an insert in the business transaction: the outbox, the relay and the inbox could go, and the job table is the history and the dead-letter list.
* Bad, because ADR 0009 and 0024 and their tests are replaced; `LISTEN` does not work through the planned pgBouncer transaction pooling; fit with Python 3.14, row-level security and the psycopg pool is unproven; Procrastinate states on PyPI that it looks for maintainers.

## More Information

* Installed sources checked 2026-12-22: taskiq 0.13.0 `middlewares/smart_retry_middleware.py` (the retry keeps `task_id`), `receiver/receiver.py` (`timeout` label, `anyio.fail_after`), `cli/scheduler/run.py` (cron via `pycron`, also used for the next run times); taskiq-redis 1.2.4 `list_schedule_source.py` (`post_send` deletes a sent one-off schedule; past ones are returned by every `get_schedules` unless `skip_past_schedules`; corrected 2026-12-22).
* Plan and acceptance criteria: [roadmap.md → M2.1](../roadmap.md#m21-jobs).

## Amendment 2026-12-22: as built

The decision stands and the status stays accepted. The code differs from the text above in these points; where they differ, the code wins. How it works is in [redis.md → Job tracking](../redis.md#job-tracking) and [outbox.md → Admin dispatches](../outbox.md#admin-dispatches).

* **Dispatch is a table sent by the relay, not a topic.** The core cannot declare an outbox topic or subscribe a task to one, because the registry builds topics and subscriptions only from modules. A replay, a "run now" and a manual start are rows in the core table `job_dispatches`, written by `dispatch_task` in the admin action's transaction; the relay (`relay_dispatches`, right after `relay_pending`) kicks the task with the row's labels and sets `dispatched_at`. A replay still carries the dead letter's outbox message id, so the inbox deduplicates; the relay gives every dispatch a fresh deadline. There is no topic `core.job_dispatch`. The relay counts `job_dispatches_sent_total`. A fourth table, `job_dispatches`, is therefore core next to `job_runs`, `dead_letters` and `job_pauses`; the lock order gains `dead_letters` → `job_dispatches`.
* **The function is `dispatch_task`** (`app.core`), with the kinds `replay`, `run_now` and `manual`. A "run now" adds the label `job_force`, which passes a pause and nothing else.
* **A pause that reaches its end is ended by the module's cron.** `jobs.end_expired_pauses` (every 5 minutes) deletes the expired pauses and records `jobs.schedule_resumed` with the system as actor and `expired: true`; there is no core cron for it. A pause past its `until` stops counting at once (`is_paused`), before the cron runs. The cron cannot be paused itself (409 `schedule_not_pausable`; `pausable: false` in the schedule list).
* **Known issue 22 had a second cause.** taskiq-redis reads overdue one-off schedules only on its first update, as written above, but taskiq's `SchedulerLoop` also remembers the id of every one-off schedule it handled (`time_tasks_last_run`) and never sends that id again while the source returns it. Reading overdue keys on every tick would not have helped. `OverdueListScheduleSource` therefore stores each overdue retry again under a new id on every update. Its retry keys expire a day past the message's deadline (known issue 24), and it writes the scheduler's presence key `jobs:scheduler:<host:pid>` (180 s) on every update.
* **Presence and counters.** Worker presence is `jobs:workers:<host:pid:suffix>` (written every 10 s, 30 s expiry); the delivery counter is `jobs:deliveries:<task id>:<retry number>` (24 h expiry), counted per attempt.
* **Timeout and deadline defaults.** Every task gets `timeout=300` and `max_age_seconds=86400` unless it sets its own. `build_registry` refuses a module task whose timeout is not above 0 or is 600 s or more, or whose `max_age_seconds` is not positive. A `TimeoutError` is a transient error, so a task with `retry_on_error` runs again after one. Only messages the relay sends (outbox messages and dispatches) get a deadline; a cron run and a direct `kiq()` have none.
* **`to verify` is settled.** taskiq 0.13's receiver runs `pre_execute`, the task and `post_execute` in one coroutine, so the middleware's `ContextVar` reaches the `task()` wrapper.
* **The overview does not fail without the broker's Redis.** It answers 200 with `state_available: false` and `queue`, `workers` and `scheduler` set to `null`, and still shows the PostgreSQL parts (outbox, open dead letters, failure rate, throughput). This is an owner decision of 2026-12-22; the design above did not cover the case.
* **Dead letters keep three labels:** `outbox_message_id`, `request_id` and `job_deadline`. A summary with more than 32 entries, a boolean or a non-integer value is not stored.
* **`jobs` has no kill switch** (`can_disable=False`): its routes are admin routes and the tracking is core.
* **Audit cross-references (owner request 2026-12-23).** Besides `jobs.dead_letter`, the module declares the entities `jobs.task` (id: the task name; label: the name, description: its module; only tasks this process knows) and `jobs.dispatch` (id: the dispatch; label: `<kind> <task name>`, description: the status of its latest run or `pending`), both readable with `jobs:job.read`, and the audit refs `task_name` → `jobs.task` and `dispatch_id` → `jobs.dispatch`. Every jobs event carries `task_name`; a replay, a run now and a manual start also carry the `dispatch_id` they created. The relay adds the label `job_dispatch_id` to each dispatched message, the worker stores it in `job_runs.dispatch_id`, and `GET /admin/jobs/dispatches/{dispatch_id}` shows a dispatch with its runs (never its arguments).
* **Not changed:** the audit events, the permissions, the entity `jobs.dead_letter`, the six pages, the badge on dead letters and the retention defaults are as decided. The `taskiq-dashboard` service and its volume were removed from the Swarm stack on 2026-12-22 with the owner's approval; `deployment/` is git-ignored, so that change is not in this repository's history.
