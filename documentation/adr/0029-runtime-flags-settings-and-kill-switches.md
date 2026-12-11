---
status: accepted
date: 2026-12-11
decision-makers: project owner
---

# Runtime flags, settings and kill switches: PostgreSQL snapshot per process, announced over Redis pub/sub

Implements the fields `flags`, `runtime_settings` and `can_disable` of [ADR 0020](0020-module-contract-v2.md) and amends it: `RuntimeSetting` gains `minimum`, `maximum` and `choices`, and the module name `core` is reserved. Roadmap item M0.6.

## Context and Problem Statement

Modules declare flags and runtime settings since the module contract v2, but nothing read them. Every value that could change lived in `Settings`, so changing it meant a restart of every process. An operator also had no way to switch off a misbehaving module without a deployment. The roadmap rewrite of 2026-12-10 decided that flags are built in, with no external service.

How does a change of a flag, a setting or a kill switch reach the API, worker and relay processes within a second, without a database or Redis round trip on every read and without losing a change when Redis is down?

## Decision Drivers

* A read is on the hot path of requests and tasks: no I/O, no `await`.
* A change reaches every process within a second, and eventually even when a message is lost.
* One source of truth that survives a Redis flush and is in the backups.
* Every change is audited.
* A module writes nothing for its kill switch.
* Little machinery: PostgreSQL and the Redis the stack already runs.

## Considered Options

* An external flag service (Unleash, flagd behind OpenFeature).
* Values in Redis only, read on every call.
* PostgreSQL as the store, a snapshot per process, reloaded on an announcement over Redis pub/sub and periodically.
* The same with PostgreSQL `LISTEN`/`NOTIFY` as the announcement.
* Periodic reload only.

## Decision Outcome

Chosen option: "PostgreSQL, a snapshot per process, Redis pub/sub and a periodic reload", because reads stay in memory, PostgreSQL stays the only truth, and a lost message only costs time. Owner decisions of 2026-12-11:

* Three core tables (`runtime_flags`, `runtime_flag_overrides`, `runtime_settings`). A row exists only while a value differs from its declaration; clearing deletes it, so a changed default in code reaches every deployment that never touched the value.
* Values are checked against the registry when they are written and again when they are loaded. A row that no longer fits (a removed module, a narrower bound) is ignored with an error log, and the default applies; nothing is deleted automatically.
* `flag_enabled` checks the user's override, the organization's override, the percentage rollout, the switched value and the default, in that order. The rollout bucket is `sha256("<flag>:<user id>") % 100`, so it differs per flag.
* A kill switch `module.<name>.enabled` per module with `can_disable`. It is global only: no rollout, no overrides. While it is off, the module's public routes answer 503 `module_disabled` and its tasks are skipped and their messages dropped, with a log line and a metric. The admin routes stay reachable.
* `RuntimeSetting` gains `minimum`, `maximum` and `choices`.
* History lives in the audit trail (`core.flag_changed`, `core.flag_override_changed`, `core.setting_changed`); there is no history table. The prefix `core.` is reserved for the core's events.
* The announcement is a generic control channel (`app:control`), whose messages name only the kind of change. Runtime log levels (M0.5) reuse it.
* Overrides have no foreign key; the account deletion (M1.4) deletes a user's overrides.
* The CLI (`flag`, `setting`) is the operator's tool until the admin pages of M2.2.

### Consequences

* Good, because `flag_enabled` and `runtime_setting` are plain function calls on an in-memory snapshot.
* Good, because a change reaches every process in milliseconds while Redis is up, and within `RUNTIME_RELOAD_SECONDS` (30 s) when it is not.
* Good, because the values are in PostgreSQL's backups and every change is in the hash-chained audit trail.
* Good, because modules get a kill switch, and its 503, without code of their own.
* Bad, because every process reloads the whole snapshot on each change and every 30 s. The tables hold only changed values, so the reads stay small.
* Bad, because a task skipped while its module is off loses its work. A module whose work must survive a switch-off needs its own catch-up.
* Bad, because the kill switch covers routes and tasks only; a direct call from another module still reaches the switched-off module.
* Neutral, because a process can serve a stale value for up to 30 s while Redis is down; `runtime_snapshot_loaded_timestamp_seconds` shows it.

## Pros and Cons of the Options

### External flag service

* Good, because targeting rules, a UI and experiments come ready.
* Bad, because it is one more service to run and secure on the single server, and its UI would sit beside the admin plane instead of in it. Ruled out by the owner on 2026-12-10.

### Redis only

* Good, because no reload logic: every read sees the current value.
* Bad, because every read is a network round trip, Redis is not backed up, and a flush or an eviction silently restores every default.

### PostgreSQL, snapshot, Redis pub/sub and periodic reload

* Good, because of fast reads, one truth and fast propagation.
* Bad, because of the snapshot machinery and the control loop in every process.

### PostgreSQL `LISTEN`/`NOTIFY`

* Good, because the announcement commits with the change and needs no Redis.
* Bad, because each process would hold a direct connection to PostgreSQL: pgBouncer in transaction mode cannot keep a `LISTEN` ([outbox.md](../outbox.md#the-relay)). Only the relay has one.

### Periodic reload only

* Good, because it is the simplest.
* Bad, because a kill switch would take up to the reload period to act; a short period puts constant load on the database.

## More Information

Design and operation: [runtime-config.md](../runtime-config.md). Schema: [database.md](../database.md#schema-runtime-flags-and-settings-core). Roadmap item M0.6.
