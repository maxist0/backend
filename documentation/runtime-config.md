# Runtime flags and settings

How feature flags, kill switches and runtime settings change while every process keeps running. Form: explanation with reference tables. The decision is [ADR 0029](adr/0029-runtime-flags-settings-and-kill-switches.md); the columns are in [database.md](database.md#schema-runtime-flags-and-settings-core).

## What there is

| Kind | Name | Value | Changed for |
|---|---|---|---|
| Feature flag | `<module>.<flag>`, declared in `Module.flags` | on or off | everyone, a percentage of users, one user, one organization |
| Kill switch | `module.<name>.enabled`, added by the registry for every module with `can_disable` | on or off | everyone only |
| Runtime setting | `<module>.<setting>`, declared in `Module.runtime_settings` | `bool`, `int`, `float` or `str`: the type of `default` | everyone |

`Settings` (environment variables) stays the place for values that need a restart or must not change without a deployment: hosts, ports, secrets, pool sizes, the admin session and step-up times, `RATE_LIMIT_ENABLED`, the audit retention. A runtime setting is a value an operator changes while the system runs: a limit, a threshold, a number of days. Its default can still come from the environment ([Precedence](#precedence)).

## Where the parts live

| Part | Where | Why there |
|---|---|---|
| Tables, snapshot, `flag_enabled`, `runtime_setting`, changes | core, `src/app/core/runtime/` | every module reads flags; the kill switch must work for a module that does nothing for it |
| Control channel | `src/app/core/control.py` | one channel for every kind of shared state; runtime log levels (roadmap M0.5) use it too |
| Kill switch on routes and tasks | `module_guard` (`runtime/guard.py`), the gate in `app.core.task` | at the edge of the module, so the module writes nothing |
| `python -m app.cli flag ...`, `setting ...` | `src/app/cli/flag.py`, `setting.py` | the operator's tool on the server, without the admin panel |
| Admin API and pages | module `config` (`src/app/modules/config/`) | the admin control plane: who may change what, with step-up and a reason ([The admin API](#the-admin-api)) |

## Declaring

```python
from app.core import Flag, Module, RuntimeSetting

module = Module(
    name="notes",
    router=router,
    flags=(
        Flag(name="notes.word_count", description="Count the words of a note"),
    ),
    runtime_settings=(
        RuntimeSetting(
            name="notes.max_length",
            description="Longest note body in characters",
            default=5000,
            minimum=1,
            maximum=100_000,
        ),
        RuntimeSetting(
            name="notes.sort",
            description="Default order of the list",
            default="newest",
            choices=("newest", "oldest", "title"),
        ),
    ),
)
```

The registry checks every declaration at startup; a broken one stops the API, the worker and the relay with `RegistryError`:

- the name carries the module's prefix and is used once; `module.<name>.enabled` belongs to the kill switch, and the module name `core` is reserved;
- `default` is a `bool`, `int`, `float` or `str`, and its type is the setting's type;
- `minimum` and `maximum` only on numbers, and `minimum` ≤ `maximum`;
- `default` and every entry of `choices` pass the setting's own rules.

`public=True` marks a flag or setting the frontend may read without signing in, from `GET /api/v1/config` ([The public configuration](#the-public-configuration)). Mark nothing public that tells an attacker more than the frontend needs.

The core declares its own settings under the reserved name `core` (`CORE_RUNTIME_SETTINGS` in `app.core.registry`); a module cannot declare a `core.` name.

### Precedence

Owner decision of 2026-12-22: **code default < environment variable < admin panel**.

| Source | Where | Applies |
|---|---|---|
| code | `RuntimeSetting.default` | always, unless one of the two below is set |
| environment | the variable `RUNTIME_<NAME>`: `RUNTIME_` and the setting's name upper-case, dots as underscores (`users.login_max_attempts` is `RUNTIME_USERS_LOGIN_MAX_ATTEMPTS`; `RuntimeSetting.env_name`) | replaces the code default in this process |
| admin | a row in `runtime_settings`, written by the admin API or `setting set` | replaces both, in every process |

- The variable is read from the same sources as `Settings` (`runtime_environment()` in `app.core.config`): the process environment, then `.env.local` with `ENVIRONMENT=dev`, then the Docker secrets in `/run/secrets`. `RUNTIME_RELOAD_SECONDS` is a `Settings` field despite its prefix and is left out.
- Each process reads them once, when it installs the runtime at startup (`start_control`, and the CLI's session), never at import. A changed variable needs a restart. Set the same variables for the API, the worker and the relay: each process uses its own.
- The value is read as the setting's type (a `bool` takes `true`, `false`, `on`, `off`, `yes`, `no`, `1`, `0`; a `float` must be finite) and checked with `RuntimeSetting.check()`. An invalid value stops the start with `RuntimeEnvironmentError` (a `ConfigurationError`), whose message names the variable and the rule, never the value: `RUNTIME_USERS_LOGIN_MAX_ATTEMPTS: users.login_max_attempts must be at most 25`. The CLI exits with 2.
- A `RUNTIME_*` variable no setting declares is logged as `runtime.unknown_environment_variable` (WARNING, with the variable's name) and ignored: a removed module or a typo does not stop a deployment, but shows in the log.
- The registry refuses two settings whose names give the same variable (`notes_x.y` and `notes.x_y`) and a setting whose variable is a `Settings` field.
- `reset_setting` deletes the row, so the value returns to the environment's default if one is set, otherwise to the code's.

### Declared settings

The built-in settings. The values in the first group were `Settings` fields until 2026-12-22; the old variables (`LOGIN_MAX_ATTEMPTS`, ...) are no longer read, and a deployment that set one must set its `RUNTIME_*` variable instead.

| Setting | Default | Bounds | Read where |
|---|---|---|---|
| `users.login_max_attempts` | 5 | 1..25 | each counted wrong password or code |
| `users.login_lockout_seconds` | 900 | 60..86400 | when a lock is set |
| `users.cleanup_retention_days` | 30 | 1..365 | each run of `users.cleanup` |
| `auth.access_token_expire_minutes` | 15 | 5..60 | each issued access token of a user session; never past the family's end |
| `auth.refresh_token_expire_days` | 30 | 1..90 | each issued refresh token; never past the family's end |
| `auth.session_max_lifetime_days` | 90 | 1..365 | each new login (the family's end) |
| `auth.login_challenge_ttl_seconds` | 300 | 30..900 | each new MFA challenge |
| `auth.login_challenge_max_attempts` | 5 | 1..10 | each MFA code tried |
| `core.idempotency_retention_hours` | 24 | 1..168 | each run of `maintenance.idempotency_cleanup` |
| `core.outbox_retention_hours` | 168 | 24..8760 | each run of `maintenance.outbox_cleanup` |
| `core.job_run_retention_days` | 30 | 1..365 | each run of `maintenance.jobs_cleanup`: run records and sent dispatches |
| `core.dead_letter_retention_days` | 90 | 7..365 | each run of `maintenance.jobs_cleanup`: dead letters, open or resolved ([redis.md](redis.md#dead-letters)) |
| `core.task_max_deliveries` | 5 | 2..50 | before each task run in the worker: the delivery cap that ends a crash loop ([redis.md](redis.md#dead-letters)) |
| `config.frontend_analytics_enabled` | false | | public: `GET /api/v1/config` |
| `config.frontend_log_level` | `warn` | `debug`, `info`, `warn`, `error`, `silent` | public: `GET /api/v1/config` |
| `organizations.*` | | | [organizations.md](organizations.md) |

How the lifetimes interact: the session family's end caps every token of it, so `auth.session_max_lifetime_days` below `auth.refresh_token_expire_days` shortens the refresh tokens; the former startup check that refused this combination is gone, because the cap already makes it safe. A new lockout threshold applies from the next failure: an account whose count is already above a lowered threshold is locked by its next failure, and that failure records the lock ([authentication.md → Counting failures](authentication.md#counting-failures)). The OpenAPI description of the `Idempotency-Key` header states the declared minimum and default, not the current value.

Kept in `Settings` on purpose: the admin session and step-up times (a runtime change would weaken the admin's own protection without a deployment), `RATE_LIMIT_ENABLED`, the audit retention (compliance), secrets, hosts, ports and the worker and middleware values read once at startup.

## Reading

```python
from app.core import flag_enabled, runtime_setting

if flag_enabled("notes.word_count", user_id=user.id):
    ...
limit = runtime_setting("notes.max_length", int)
```

Both read the process's snapshot: no `await`, no database, no Redis. Call them where the decision is made, not at import: the value can change at any time.

`flag_enabled(name, *, user_id=None, org_id=None)` returns the first that applies:

1. the user's override (needs `user_id`);
2. the organization's override (needs `org_id`);
3. the percentage rollout (needs `user_id`);
4. the switched value;
5. the declared `default`.

`runtime_setting(name, kind)` returns the stored value, else the environment's default, else the code's ([Precedence](#precedence)). `setting_env_default(name)` returns the environment's default, `None` when the variable is unset. `kind` is the declared type and makes the result typed; `runtime_setting("notes.max_length", str)` raises `TypeError`, and so does `int` for a `bool` setting.

| Error | Cause |
|---|---|
| `LookupError` | no module declares the name: a typo, or the module is not in `MODULES` |
| `TypeError` | `kind` is not the declared type |
| `RuntimeNotReadyError` | the process never installed the runtime: a script or a unit test, see [Tests](#tests) |

### Percentage rollout

A rollout of N % turns the flag on for the users whose bucket is below N. The bucket is `sha256("<flag>:<user id>") % 100`:

- a user keeps the same bucket, so the flag does not flicker between requests;
- raising the percentage only adds users; lowering it only removes them;
- the bucket differs per flag, so the same users are not always the first.

A caller without `user_id` (anonymous) gets the switched value. Overrides still win over the rollout.

## Tables

The three tables hold only what differs from the declarations. A row exists while a value is changed; clearing or resetting deletes it, and the default applies again. A new default in the code therefore reaches every deployment that never changed the value.

| Table | Key | Holds |
|---|---|---|
| `runtime_flags` | flag name | `enabled` and an optional `rollout_percent` (0 to 100) |
| `runtime_flag_overrides` | flag, `subject_type` (`user`, `org`), `subject_id` | `enabled` |
| `runtime_settings` | setting name | `value` as a JSON scalar |

When the snapshot is loaded, every row is checked against the registry:

| Row | What happens |
|---|---|
| a name no module declares (a module was removed) | ignored; `flag list` and `setting list` show it as "not declared (ignored)" |
| a setting value of the wrong type, out of bounds or not among the choices | ignored, the default applies; logged as `runtime.invalid_setting_ignored` (ERROR) |
| a rollout on a kill switch | the rollout is ignored; `runtime.kill_switch_rollout_ignored` (ERROR) |
| an override on a kill switch | ignored; `runtime.kill_switch_override_ignored` (ERROR) |

The service refuses all of these, so they appear only after a declaration changed or a row was written by hand. Rows are never deleted automatically; `flag clear` and `setting reset` remove them.

`subject_id` has no foreign key: the core does not depend on `users` or on the table `organizations` of a module. The organization deletion of roadmap M1.4 must delete the organization's overrides (`subject_type = 'org'`) too. The account deletion of roadmap M1.4 must delete the user's overrides (`subject_type = 'user'`, index `ix_runtime_flag_overrides_subject`).

## Changing values

| Function (`app.core.runtime`) | Audit event | Refuses |
|---|---|---|
| `set_flag(db, name, *, enabled, rollout_percent=None, actor, reason=None, ip_address=None)` | `core.flag_changed` | an undeclared flag, a percentage outside 0 to 100, a rollout on a kill switch |
| `clear_flag(db, name, *, actor, reason=None, ip_address=None)` | `core.flag_changed` | an undeclared flag |
| `set_flag_override(db, name, subject_type, subject_id, *, enabled, actor, reason=None, ip_address=None)` | `core.flag_override_changed` | an undeclared flag, a kill switch |
| `clear_flag_override(db, name, subject_type, subject_id, *, actor, reason=None, ip_address=None)` | `core.flag_override_changed` | an undeclared flag, a kill switch |
| `set_setting(db, name, value, *, actor, reason=None, ip_address=None)` | `core.setting_changed` | an undeclared setting, a value the declaration does not allow |
| `reset_setting(db, name, *, actor, reason=None, ip_address=None)` | `core.setting_changed` | an undeclared setting |

Each function is one use case: it locks the current row (`FOR UPDATE`), writes, records the audit event, commits and then announces the change on the control channel. A refusal raises `RuntimeConfigError` (a `ValueError`) with the reason and writes nothing. `clear_*` and `reset_setting` return `False` when there was nothing to remove; then they record no event. `set_setting` converts the value to the declared type (an `int` for a `float` setting) and returns what it stored.

The event's `details` hold the name and the old and new values; `None` stands for the declared default. A float is recorded as its text. A user override names the user as the target, stored as the user's pseudonym ([audit.md](audit.md#writing-an-event)); an organization override stores the organization in `org_id`. `actor` is an `Actor(actor_type, user_id)`; the CLI passes `SYSTEM_ACTOR`. `reason` is an `AuditReason(category, text)`: the category goes into `details` as `reason_category`, the text into the event's client data ([audit.md → Reasons](audit.md#reasons)); `ip_address` is the admin's client address, also client data. All three functions are exported through `app.core` for the `config` module. A string setting's value lands in the audit trail, so a setting never holds personal data or a secret.

The core's own audit events use the prefix `core.`; a module cannot declare it.

## The control channel

PostgreSQL is the source of truth. Redis only tells the processes to look:

1. After the commit, the change publishes `runtime` on the Redis pub/sub channel `app:control`. The message holds only the kind of change.
2. Every API, worker and relay process subscribes at startup and reloads the snapshot from PostgreSQL when the message arrives.
3. Every process also reloads after each (re)subscribe and at least every `RUNTIME_RELOAD_SECONDS` (default 30), so a lost message or a Redis outage costs only time.

| Situation | Outcome |
|---|---|
| Redis is down when the change is made | the change commits; `control.announce_failed` (WARNING); the processes see it within `RUNTIME_RELOAD_SECONDS` |
| Redis is down for a process | `control.channel_unavailable` (WARNING), a new subscribe every 2 s; the periodic reload continues |
| A reload fails (database down) | the old values stay; `runtime.reload_failed` (ERROR) and `runtime_reload_errors_total`; the next announcement or period tries again |
| The first load at startup fails | the process does not start, like with an unreachable database |
| An unknown kind arrives | ignored with `control.unknown_kind` (WARNING) |

Handlers run one at a time, so two reloads of one process never overlap. A message names no value, so a forged message on the channel can only cause a reload. Redis pub/sub ignores the database number: two applications on one Redis server hear each other's announcements, which only costs them reloads.

`start_control(registry, session_factory, client, settings)` installs the runtime, does the first load and starts the loop; `stop_control(task)` ends it. The API calls them in its lifespan, the worker in `WORKER_STARTUP` and `WORKER_SHUTDOWN`, the relay around its loops. A new kind of shared state adds a constant beside `RUNTIME_CHANGED` and a handler in `start_control`.

| Kind | Source of truth | Handler |
|---|---|---|
| `runtime` | PostgreSQL (`runtime_flags`, `runtime_flag_overrides`, `runtime_settings`) | `refresh_runtime`: reloads the snapshot |
| `log_levels` | the Redis hash `app:log_levels` | `refresh_log_levels`: applies the runtime log levels ([logging.md](logging.md#runtime-log-levels)) |
| `jobs_pauses` | PostgreSQL (`job_pauses`) | `refresh_pauses`: reloads the process's snapshot of the paused tasks ([redis.md](redis.md#pauses)); a failed reload keeps the old snapshot (`jobs.pauses_reload_failed`) |

## Kill switches

Every module with `can_disable=True` (the default) gets the flag `module.<name>.enabled`, default on. Of the built-in modules only `organizations` has one; the others set `can_disable=False`:

- `users` and `auth`: everything else needs them;
- `permissions`: its state must stay visible;
- `audit`: its routes are admin routes, which stay reachable while a module is off, and the trail itself is core (`record_audit`), so the switch would change nothing;
- `config`: switching it off would take away the switches themselves;
- `jobs`: its routes are admin routes, which stay reachable while a module is off, and the tracking is core; a switch would only stop the task that ends expired pauses;
- `admin`: without it the admin panel cannot be used.

While the switch is off:

| Part | Behaviour |
|---|---|
| Public routes | 503 `module_disabled` (problem+json), documented in the OpenAPI of each route. The check is a dependency of the module's router, so it runs before the route's own dependencies: no rate limit is counted, no idempotent response replayed |
| Admin routes | unchanged, so an admin can still look at and repair the module's data |
| Tasks | skipped before they run: `task.skipped_module_disabled` (WARNING), `tasks_skipped_module_disabled_total{task_name}`. The message is acknowledged and its work is dropped; a periodic task runs again at its next time |
| Outbox | the relay still sends the messages, and the worker drops them as above. Work that must survive a switch-off needs its own catch-up, for example a periodic task that finds unprocessed rows |
| Core tasks | never skipped |

A kill switch is global: `flag set module.<name>.enabled off|on` or `PUT /admin/config/kill-switches/<name>`, no rollout, no overrides. Switching it on again restores the module without a restart, within a second while Redis is up.

The module writes nothing for any of this. In `create_app()` every such module router gets `dependencies=[module_guard(name)]`, and `install_runtime` hands the task gate to `app.core.task`. The switch covers routes and tasks only: another module that calls a switched-off module's public functions directly is not stopped.

## The CLI

```bash
uv run python -m app.cli --env dev flag list
uv run python -m app.cli --env dev flag set notes.word_count on --rollout 25
uv run python -m app.cli --env dev flag clear notes.word_count
uv run python -m app.cli --env dev flag override notes.word_count --user <user id> off
uv run python -m app.cli --env dev flag override notes.word_count --org <org id> clear
uv run python -m app.cli --env dev flag set module.notes.enabled off

uv run python -m app.cli --env dev setting list
uv run python -m app.cli --env dev setting set notes.max_length 8000
uv run python -m app.cli --env dev setting reset notes.max_length

uv run python -m app.cli --env dev flag set module.notes.enabled off \
  --reason-category incident --reason "ticket 4711"
```

- `list` prints each declared name with its value and where it comes from: `(code)`, `(env)` (its `RUNTIME_*` variable in the CLI's own process) or `(admin)` for flags and settings a person changed; flags print the default marked "(default)". Then notes: kill switch, rollout, number of overrides, the setting's type and rules, public. Stored rows without a declaration follow, marked "not declared (ignored)".
- `setting set` reads VALUE as the declared type (`RuntimeSetting.parse`); a `bool` takes `true`, `false`, `on`, `off`, `yes`, `no`, `1` or `0`. `setting reset` returns to the environment's default if set, otherwise the code's.
- Every change command takes `--reason-category` (`incident`, `incident_resolved` (the incident is over, a temporary change is taken back), `debugging`, `maintenance`, `rollout`, `support` (a ticket or a customer's request), `other`) and `--reason TEXT`; both are optional on the command line, and `--reason` needs a category ([audit.md → Reasons](audit.md#reasons)).
- Every change is audited with the actor `system` and announced. Without Redis the CLI warns and the change still counts; the processes pick it up with their next periodic reload.
- Results go to stdout, one line per change (`OK notes.max_length = 8000`); the log lines go to stderr.
- Exit code 0 on success, also when there was nothing to clear; 1 when the change was refused, with the reason on stderr; 2 for a usage or configuration error.

The CLI connects as `app_rw`, like the application. The admin API calls the same service functions with the admin as the actor.

## The admin API

The module `config` serves the admin pages "Module & Laufzeit" (`/admin/config/modules`: kill switches and runtime log levels) and "Flags & Settings" (`/admin/config/flags`). Its admin routes live under `<API_PREFIX>/admin/config` behind the admin session ([authentication.md → Admin session](authentication.md#admin-session)); its one public route is `GET /config` ([The public configuration](#the-public-configuration)). It has no kill switch of its own. Owner decisions of 2026-12-21: log levels, kill switches, flags and settings belong to `config`, not to `admin`; every change needs a step-up and a reason.

| Method | Path | Permission | Answer; errors |
|---|---|---|---|
| GET | `/modules` | `config:runtime.read` | every module in `MODULES` order with its kill switch and log level, then the core's log targets; while Redis is unreachable `log_levels_available` is false and only the kill switches are shown |
| PUT | `/log-levels/{target}` | `config:runtime.manage` | `{level, ttl_seconds, reason}`; the target's state; 404 `log_target_not_found`, 503 `log_levels_unavailable` |
| POST | `/log-levels/{target}/reset` | `config:runtime.manage` | `{reason}`; 409 `log_level_already_default` |
| PUT | `/kill-switches/{module}` | `config:runtime.manage` | `{enabled, reason}`; 404 `kill_switch_not_found` for a module without a kill switch |
| GET | `/flags` | `config:runtime.read` | every declared flag except the kill switches, sorted by name; not paginated, the set is the modules' declarations |
| PUT | `/flags/{name}` | `config:runtime.manage` | `{enabled, rollout_percent?, reason}`; 404 `flag_not_found` (also for a kill switch) |
| POST | `/flags/{name}/reset` | `config:runtime.manage` | `{reason}`; 409 `flag_already_default` |
| GET | `/flags/{name}/overrides` | `config:runtime.read` | `Page` of overrides, by subject id descending; filter `subject_type` |
| PUT | `/flags/{name}/overrides/{subject_type}/{subject_id}` | `config:runtime.manage` | `{enabled, reason}`; `subject_type` is `user` or `org` |
| POST | `/flags/{name}/overrides/{subject_type}/{subject_id}/reset` | `config:runtime.manage` | `{reason}`; 204; 404 `flag_override_not_found` |
| GET | `/settings` | `config:runtime.read` | every declared setting, the core's included (`module` is `core`), with type, `default` (what a reset returns to), `code_default`, `env_default` (`null`: not set), current `value`, `source` (`code`, `env` or `admin`), `minimum`, `maximum`, `choices` |
| PUT | `/settings/{name}` | `config:runtime.manage` | `{value, reason}`; 400 `invalid_setting_value` with the rule in `detail`; 404 `setting_not_found` |
| POST | `/settings/{name}/reset` | `config:runtime.manage` | `{reason}`; back to the environment's default if set, otherwise the code's; 409 `setting_already_default` |

- `config:runtime.read` is held by `admin` and `support`; `config:runtime.manage` by `admin` (and `superadmin`). `manage` is `sensitive`, so every change needs a second factor within `STEP_UP_MAX_AGE_MINUTES` (403 `step_up_required`).
- `reason` is `{category, text}`: `category` one of `incident`, `incident_resolved` (the incident is over, a temporary change is taken back), `debugging`, `maintenance`, `rollout`, `support` (a ticket or a customer's request), `other`; `text` trimmed, 3 to 500 characters. Both are required on the admin API. The category stays in the event's hashed `details`; the text may name people and is kept with the client data ([audit.md → Reasons](audit.md#reasons)).
- Every change route has the rate limit `config.change.user` (30 a minute per admin) and `AdminIdempotent`. A reset with nothing to reset is an error (409, or 404 for an override), not a quiet success: the core function rolls back in that case, which would drop the idempotency key on a success path.
- The pages read the source of truth: the stored rows in PostgreSQL and the Redis hash of the log levels, not the process's snapshot. A subject of an override is not looked up; an id that names no one has no effect.
- The module writes no audit events of its own: the core records `core.flag_changed`, `core.flag_override_changed`, `core.setting_changed` and `core.log_level_changed`, with the admin as the actor, the client address and the reason.

## The public configuration

`GET <API_PREFIX>/config` (module `config`) answers without sign-in:

```json
{
  "api_version": "1.4.0",
  "flags": {"notes.word_count": false},
  "settings": {"config.frontend_analytics_enabled": false, "config.frontend_log_level": "warn"}
}
```

- `api_version` is `APP_VERSION`, the version in the OpenAPI document.
- `flags` holds every flag declared `public=True`, with its global value: overrides and percentage rollouts are not applied, because the answer is the same for every caller. Kill switches are never public.
- `settings` holds every setting declared `public=True` with its current value ([Precedence](#precedence)).
- The answer comes from the process's snapshot, so an admin change shows within a second. Rate limits `config.public.ip` (120 a minute per address) and `config.public.ipv6_48` (600 a minute per IPv6 /48); 429 `rate_limited`.
- Not cached: the response keeps the central `Cache-Control: no-store`. A short cache time (roadmap M2.2 allows one) would need a `Cache-Control` set by the route, and headers are set centrally ([AGENTS.md → Security rules](../AGENTS.md#security-rules)); it needs an owner decision.
- The active legal document versions and the ALTCHA settings are added by their modules as public settings when those are built.

## Monitoring

Every process (API, worker, relay) exposes these on its metrics endpoint ([monitoring.md](monitoring.md)):

| Metric | Type | Alert when |
|---|---|---|
| `runtime_snapshot_loaded_timestamp_seconds` | gauge, Unix time of the last successful load; the worker reports its oldest process | older than a few `RUNTIME_RELOAD_SECONDS`: the process runs on stale values |
| `runtime_reload_errors_total` | counter | rising |
| `tasks_skipped_module_disabled_total` | counter, `task_name`; worker only | rising while no module is meant to be off |

## Tests

- **Unit tests** set values without a database: `install_runtime(registry, RuntimeSnapshot(flags={"notes.word_count": FlagRule(enabled=True)}))` from `app.core.runtime`. `reset_runtime(monkeypatch)` in `tests/helpers.py` puts the process state back after the test.
- **Integration tests** run the app's lifespan, so the runtime is installed and the control loop runs. Change a value with the service functions inside the app's loop (`call_in_app`), then call `reload_runtime(app.state.session_factory)` there to make it current at once, instead of waiting for the announcement. `tests/integration/core/test_kill_switch.py` waits for the announcement instead, because that is what it tests. `set_runtime_setting(client, db, name, value)` in `tests/helpers.py` stores a setting and reloads. An environment default is set with `monkeypatch.setenv("RUNTIME_<NAME>", ...)` in a fixture that runs before `client`, because the app reads the variables when it starts.
- `clean_db` truncates the three tables before each test, so every test starts with the defaults.

## Related

- [ADR 0029](adr/0029-runtime-flags-settings-and-kill-switches.md)
- [modules.md → What a module declares](modules.md#what-a-module-declares)
- [audit.md](audit.md): the `core.*` events and [reasons](audit.md#reasons)
- [permissions.md → The config module](permissions.md#the-config-module)
- [redis.md](redis.md): what else lives in Redis
