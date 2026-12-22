---
status: accepted, amended 2026-12-21 (admin API in module config, reasons) and 2026-12-22 (environment defaults, settings moved from the environment, public configuration)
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

## Amendment 2026-12-21: the admin API in module `config`, reasons

Roadmap M2.2 and the M2.6 item "runtime log levels, kill switches". Owner decisions of 2026-12-21.

* **Owner.** Runtime log levels, kill switches, flags and settings get their admin API and pages in a new module `config`, not in `admin`. `admin` keeps the aggregation (manifest, tools). `config` is registered after `audit` and before `admin` (`core ← users ← auth ← permissions ← organizations ← audit ← config ← admin`), has `can_disable=False` (switching it off would take away the switches). Its public router serves `GET /api/v1/config` since the amendment of 2026-12-22.
* **Permissions.** `config:runtime.read` (`admin`, `support`) for the pages and every read; `config:runtime.manage` (`admin`), `sensitive`, implies `read`, for every change. So every change needs a step-up.
* **Reason on every change.** The admin API requires `reason: {category, text}`; the CLI takes it as `--reason-category` and `--reason`, optional. The category is one of `incident`, `incident_resolved` (the incident is over, a temporary change is taken back), `debugging`, `maintenance`, `rollout`, `support` (a ticket or a customer's request), `other` and is stored in the event's hashed `details` as `reason_category`. The text (3 to 500 characters on the API) may name people, so it is client data: the new nullable column `audit_event_pii.reason` (revision `993d23dba3cf`), outside the hash, deleted after `AUDIT_PII_RETENTION_DAYS` and with the account of the admin who wrote it. This is a core change: `AuditReason(category, text)` and `ReasonCategory` in `app.core.audit`, a `reason=` parameter on `record_audit`, and `reason=` and `ip_address=` on `set_flag`, `clear_flag`, `set_flag_override`, `clear_flag_override`, `set_setting`, `reset_setting`, `set_log_level` and `clear_log_level`. The facade `app.core` exports these functions, `RuntimeConfigError`, `LogLevelError`, the three runtime models, `SubjectType`, `kill_switch_name`, `list_log_levels`, `log_targets`, `CORE_TARGET` and `LogLevelOverride`, because a module imports only from the facade. Impersonation (M2.6) will reuse `AuditReason`.
* **Shape of the API.** Under `<API_PREFIX>/admin/config`: `GET /modules`, `PUT /log-levels/{target}` and `POST .../reset`, `PUT /kill-switches/{module}`, `GET /flags`, `PUT /flags/{name}` and `POST .../reset`, `GET /flags/{name}/overrides`, `PUT /flags/{name}/overrides/{subject_type}/{subject_id}` and `POST .../reset`, `GET /settings`, `PUT /settings/{name}` and `POST .../reset` ([runtime-config.md → The admin API](../runtime-config.md#the-admin-api)). Kill switches are changed only as modules: the flag routes answer 404 `flag_not_found` for `module.<name>.enabled`, so there is one way to switch a module.
* **A no-op reset is an error.** The core's `clear_*` and `reset_setting` roll back and return `False` when there is nothing to remove. Behind `AdminIdempotent` a rollback on a success path drops the request's idempotency key, so the API answers 409 (`log_level_already_default`, `flag_already_default`, `setting_already_default`) or 404 (`flag_override_not_found`) right after it. Considered: a 200 that reads the state first and skips the call (a race between the read and the call would still reach the rollback).
* **Failure.** While Redis is unreachable, a log-level change answers 503 `log_levels_unavailable` and changes nothing; the modules page still shows the kill switches, read from PostgreSQL, with `log_levels_available: false`. Flags, settings and kill switches need no Redis to change; the processes pick them up with their periodic reload.
* **Not built.** The cache flush of M2.6: no module uses `@cached` or declares `AdminContribution.cache_prefixes`, so it has no user yet.

## Amendment 2026-12-22: environment defaults, settings moved from the environment, public configuration

Owner decisions of 2026-12-22, all core changes approved with them.

* **Precedence: code default < environment variable < admin panel.** Each `RuntimeSetting` can get its default from the variable `RUNTIME_<NAME>`: `RUNTIME_` and the name upper-case with dots as underscores (`RuntimeSetting.env_name`). A generic convention, so a module declares a setting without touching `Settings`. `runtime_environment()` in `app.core.config` reads the variables from the sources of `Settings` (process environment, `.env.local` in `dev`, `/run/secrets`); `install_runtime(..., environment=...)` reads them once per process at startup, never at import, parses them as the setting's type (`RuntimeSetting.parse`) and checks them (`check`). An invalid value stops the start with `RuntimeEnvironmentError`, naming the variable and the rule but not the value. An unknown `RUNTIME_*` variable is logged as a warning (`runtime.unknown_environment_variable`) instead of stopping the start: a removed module must not break a deployment. The registry refuses two settings with the same variable and a variable that is a `Settings` field (`RUNTIME_RELOAD_SECONDS`). A reset returns to the environment's default if set, otherwise the code's. Considered: one pydantic-settings model per module (modules would extend the core's `Settings`), and a single JSON variable (unreadable in a stack file).
* **Admin API.** `SettingResponse` keeps `default`, now the value a reset returns to (the environment's if set), and adds `code_default`, `env_default` (`null` when unset) and `source` (`code`, `env`, `admin`). `setting list` prints the source.
* **Values moved from `Settings` to runtime settings,** declared by the module that reads them and read at the point of decision with `runtime_setting()`: `users.login_max_attempts` (1..25, was `LOGIN_MAX_ATTEMPTS` 1..100), `users.login_lockout_seconds` (60..86400, was 1..86400), `users.cleanup_retention_days` (was `AUTH_CLEANUP_RETENTION_DAYS`), `auth.login_challenge_max_attempts`, `auth.login_challenge_ttl_seconds`, `auth.access_token_expire_minutes` (5..60, had no bounds), `auth.refresh_token_expire_days` (1..90, had no bounds), `auth.session_max_lifetime_days`, and the core's `core.idempotency_retention_hours` and `core.outbox_retention_hours` (`CORE_RUNTIME_SETTINGS` in `app.core.registry`, under the reserved name `core`). The old variables are no longer read; a deployment that set one sets the `RUNTIME_*` variable instead. Kept in `Settings`: the admin session and step-up times, `RATE_LIMIT_ENABLED`, the audit retention, secrets, hosts, ports and the values read once at startup.
* **Consequences of runtime values.** `create_access_token` takes its lifetime from the caller (no default from `Settings`). The startup check "session lifetime at least the refresh lifetime" is gone: every token is capped by its family's end, so a shorter family only shortens the refresh tokens. A lock is recorded by the failure that set it (`register_failed_login` returns `lock_set`), no longer by comparing the count with the threshold, which a lowered threshold would skip. The OpenAPI text of `Idempotency-Key` states the declared minimum and default.
* **Public configuration.** `GET /api/v1/config` (module `config`) answers without sign-in with `api_version` (`APP_VERSION`), the public flags with their global value (no overrides, no rollout: the answer is the same for everyone) and the public settings. Rate-limited per address and per IPv6 /48. `config` declares two public settings, `config.frontend_analytics_enabled` and `config.frontend_log_level`. Not cached: `Cache-Control` stays the central `no-store`, because headers are not set per route; a short cache time needs its own decision.
* **Reason categories** gain `incident_resolved` and `support`.
* **Kill switches.** `audit` gets `can_disable=False`: its routes are admin routes, which stay reachable while a module is off, and the trail is core, so the switch did nothing. `organizations` is the only built-in module with a kill switch.
