# Runtime flags and settings

How feature flags, kill switches and runtime settings change while every process keeps running. Form: explanation with reference tables. The decision is [ADR 0029](adr/0029-runtime-flags-settings-and-kill-switches.md); the columns are in [database.md](database.md#schema-runtime-flags-and-settings-core).

## What there is

| Kind | Name | Value | Changed for |
|---|---|---|---|
| Feature flag | `<module>.<flag>`, declared in `Module.flags` | on or off | everyone, a percentage of users, one user, one organization |
| Kill switch | `module.<name>.enabled`, added by the registry for every module with `can_disable` | on or off | everyone only |
| Runtime setting | `<module>.<setting>`, declared in `Module.runtime_settings` | `bool`, `int`, `float` or `str`: the type of `default` | everyone |

`Settings` (environment variables) stays the place for values that need a restart: hosts, secrets, pool sizes. A runtime setting is a value an operator changes while the system runs: a limit, a threshold, a number of days.

## Where the parts live

| Part | Where | Why there |
|---|---|---|
| Tables, snapshot, `flag_enabled`, `runtime_setting`, changes | core, `src/app/core/runtime/` | every module reads flags; the kill switch must work for a module that does nothing for it |
| Control channel | `src/app/core/control.py` | one channel for every kind of shared state; runtime log levels (roadmap M0.5) use it too |
| Kill switch on routes and tasks | `module_guard` (`runtime/guard.py`), the gate in `app.core.task` | at the edge of the module, so the module writes nothing |
| `python -m app.cli flag ...`, `setting ...` | `src/app/cli/flag.py`, `setting.py` | the operator's tool until the admin pages of roadmap M2.2 |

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

`public=True` marks a flag or setting the frontend may read without signing in. Nothing serves it yet: the endpoint comes with roadmap M2.2.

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

`runtime_setting(name, kind)` returns the changed value or the default. `kind` is the declared type and makes the result typed; `runtime_setting("notes.max_length", str)` raises `TypeError`, and so does `int` for a `bool` setting.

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
| `set_flag(db, name, *, enabled, rollout_percent=None, actor)` | `core.flag_changed` | an undeclared flag, a percentage outside 0 to 100, a rollout on a kill switch |
| `clear_flag(db, name, *, actor)` | `core.flag_changed` | an undeclared flag |
| `set_flag_override(db, name, subject_type, subject_id, *, enabled, actor)` | `core.flag_override_changed` | an undeclared flag, a kill switch |
| `clear_flag_override(db, name, subject_type, subject_id, *, actor)` | `core.flag_override_changed` | an undeclared flag, a kill switch |
| `set_setting(db, name, value, *, actor)` | `core.setting_changed` | an undeclared setting, a value the declaration does not allow |
| `reset_setting(db, name, *, actor)` | `core.setting_changed` | an undeclared setting |

Each function is one use case: it locks the current row (`FOR UPDATE`), writes, records the audit event, commits and then announces the change on the control channel. A refusal raises `RuntimeConfigError` (a `ValueError`) with the reason and writes nothing. `clear_*` and `reset_setting` return `False` when there was nothing to remove; then they record no event. `set_setting` converts the value to the declared type (an `int` for a `float` setting) and returns what it stored.

The event's `details` hold the name and the old and new values; `None` stands for the declared default. A float is recorded as its text. A user override names the user as the target, stored as the user's pseudonym ([audit.md](audit.md#writing-an-event)); an organization override stores the organization in `org_id`. `actor` is an `Actor(actor_type, user_id)`; the CLI passes `SYSTEM_ACTOR`. A string setting's value lands in the audit trail, so a setting never holds personal data or a secret.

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

## Kill switches

Every module with `can_disable=True` (the default) gets the flag `module.<name>.enabled`, default on. `users` and `auth` set `can_disable=False`: everything else needs them. While the switch is off:

| Part | Behaviour |
|---|---|
| Public routes | 503 `module_disabled` (problem+json), documented in the OpenAPI of each route. The check is a dependency of the module's router, so it runs before the route's own dependencies: no rate limit is counted, no idempotent response replayed |
| Admin routes | unchanged, so an admin can still look at and repair the module's data |
| Tasks | skipped before they run: `task.skipped_module_disabled` (WARNING), `tasks_skipped_module_disabled_total{task_name}`. The message is acknowledged and its work is dropped; a periodic task runs again at its next time |
| Outbox | the relay still sends the messages, and the worker drops them as above. Work that must survive a switch-off needs its own catch-up, for example a periodic task that finds unprocessed rows |
| Core tasks | never skipped |

A kill switch is global: `flag set module.<name>.enabled off|on`, no rollout, no overrides. Switching it on again restores the module without a restart, within a second while Redis is up.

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
```

- `list` prints each declared name with its value, or the default marked "(default)", and notes: kill switch, rollout, number of overrides, the setting's type and rules, public. Stored rows without a declaration follow, marked "not declared (ignored)".
- `setting set` reads VALUE as the declared type; a `bool` takes `true`, `false`, `on`, `off`, `yes`, `no`, `1` or `0`.
- Every change is audited with the actor `system` and announced. Without Redis the CLI warns and the change still counts; the processes pick it up with their next periodic reload.
- Results go to stdout, one line per change (`OK notes.max_length = 8000`); the log lines go to stderr.
- Exit code 0 on success, also when there was nothing to clear; 1 when the change was refused, with the reason on stderr; 2 for a usage or configuration error.

The CLI connects as `app_rw`, like the application. The admin pages of roadmap M2.2 call the same service functions with the admin as the actor.

## Monitoring

Every process (API, worker, relay) exposes these on its metrics endpoint ([monitoring.md](monitoring.md)):

| Metric | Type | Alert when |
|---|---|---|
| `runtime_snapshot_loaded_timestamp_seconds` | gauge, Unix time of the last successful load; the worker reports its oldest process | older than a few `RUNTIME_RELOAD_SECONDS`: the process runs on stale values |
| `runtime_reload_errors_total` | counter | rising |
| `tasks_skipped_module_disabled_total` | counter, `task_name`; worker only | rising while no module is meant to be off |

## Tests

- **Unit tests** set values without a database: `install_runtime(registry, RuntimeSnapshot(flags={"notes.word_count": FlagRule(enabled=True)}))` from `app.core.runtime`. `reset_runtime(monkeypatch)` in `tests/helpers.py` puts the process state back after the test.
- **Integration tests** run the app's lifespan, so the runtime is installed and the control loop runs. Change a value with the service functions inside the app's loop (`call_in_app`), then call `reload_runtime(app.state.session_factory)` there to make it current at once, instead of waiting for the announcement. `tests/integration/core/test_kill_switch.py` waits for the announcement instead, because that is what it tests.
- `clean_db` truncates the three tables before each test, so every test starts with the defaults.

## Related

- [ADR 0029](adr/0029-runtime-flags-settings-and-kill-switches.md)
- [modules.md → What a module declares](modules.md#what-a-module-declares)
- [audit.md](audit.md): the `core.*` events
- [redis.md](redis.md): what else lives in Redis
