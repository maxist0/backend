# Logging

How the backend writes logs, which fields and events exist, and what must never be logged. Form: explanation with reference tables. The decision is [ADR 0004](adr/0004-logging-stdout-only.md); the rules for code are in [AGENTS.md → Security rules](../AGENTS.md#security-rules) and [Code style](../AGENTS.md#code-style).

## Pipeline

The application writes logs to **stdout only**. A collector (Alloy and Loki in the monitoring stack, or the Docker log driver) reads the container output; the application exports nothing itself.

`setup_logging(settings)` in `src/app/core/logging.py` configures structlog and the stdlib root logger with one handler, so records from structlog and from stdlib loggers (uvicorn, SQLAlchemy, taskiq) share one pipeline:

| `ENVIRONMENT` | Output |
|---|---|
| `dev` | coloured console renderer (colour only on a TTY; on Windows only when `colorama` is installed) |
| everything else | one JSON object per line |

Each process calls it once: the API in its lifespan, a worker process in the `WORKER_STARTUP` hook, the scheduler in `CLIENT_STARTUP`. Importing a module configures nothing. The `flag`, `setting` and `log-level` commands of the CLI pass `stream=sys.stderr`, so their log lines stay out of the results on stdout.

Level and switches:

| Setting | Default | Effect |
|---|---|---|
| `LOG_LEVEL` | `INFO` | Level of the root logger. An unknown name falls back to `INFO` |
| `ACCESS_LOG_ENABLED` | `true` | One `http.access` event per request |

Fixed adjustments: uvicorn's own handlers are removed and its access log is replaced by `http.access`; `sqlalchemy` and `python_multipart` stay at `WARNING`; the `taskiq` logger never goes below `INFO`, whatever `LOG_LEVEL` says, because taskiq logs whole task messages at DEBUG.

## Runtime log levels

An operator can change the level of one module, or of the core, in every API, worker and relay process for up to one hour, without a restart. The level reverts on its own. Code in `src/app/core/log_levels/`; roadmap M0.5. There are two ways to do it: the CLI below, and the admin page "Module & Laufzeit" of the module `config` (`PUT /api/v1/admin/config/log-levels/{target}`, `POST .../reset`; [runtime-config.md → The admin API](runtime-config.md#the-admin-api)), which needs `config:runtime.manage`, a recent second factor and a reason.

```bash
uv run python -m app.cli --env dev log-level set audit DEBUG --ttl 10m
uv run python -m app.cli --env dev log-level list
uv run python -m app.cli --env dev log-level list --active
uv run python -m app.cli --env dev log-level clear audit
uv run python -m app.cli --env dev log-level set core.outbox DEBUG \
  --reason-category debugging --reason "relay backlog"
```

`list` prints every target you can choose, with its effective level and where that comes from. The order is the modules of `MODULES`, then `core`, then the core areas. `--active` prints only the overrides:

```
users        INFO     LOG_LEVEL
auth         INFO     LOG_LEVEL
audit        DEBUG    override, 9m 58s left
core         WARNING  override, 4m 12s left
core.admin   WARNING  from core
core.outbox  DEBUG    override, 1m 3s left
```

A core area without its own override inherits the override of `core`, because its logger is a child of `app.core`. `LOG_LEVEL` is shown as the CLI's environment sets it, which is the same `.env` the processes read.

| Target | Logger | Covers |
|---|---|---|
| `<module>` (a name in `MODULES`) | `app.modules.<module>` | the whole module, because loggers are named after the file (`get_logger(__name__)`) |
| `core` | `app.core` | the whole core |
| `core.<area>` | `app.core.<area>` | one top-level file or package of the core, such as `core.outbox` |

- Levels are `DEBUG`, `INFO`, `WARNING` and `ERROR`. The TTL is 1 s to 1 h. The CLI takes `30s`, `10m` or `1h`, and defaults to `15m`.
- No other logger can be a target: not the root, not `taskiq`, `sqlalchemy` or `httpx`. At DEBUG these log task messages, SQL parameters and URLs. The `taskiq` logger therefore never goes below `INFO`.
- DEBUG output follows the same rules as INFO: no personal data, no secrets ([Writing log events](#writing-log-events)). A module that writes DEBUG lines must be safe to switch on in production.

How it works:

1. `set_log_level` checks the change, records the audit event `core.log_level_changed` (with `target`, `old_level`, `new_level`, `ttl_seconds` and, when given, `reason_category`; actor `system` from the CLI, the admin from the admin API; the reason text and the admin's address go into the client data, [audit.md → Reasons](audit.md#reasons)) and writes the field `<target>` = `<LEVEL>:<expiry>` to the Redis hash `app:log_levels` on the cache instance. The expiry is in Unix milliseconds on the Redis server's clock (`TIME`), so hosts whose clocks differ still agree on it. The write also sets the hash's own TTL to 1 hour; every live field ends before that, so the key TTL only removes leftovers. It then commits, and announces `log_levels` on the [control channel](runtime-config.md#the-control-channel). If the commit fails, it puts the previous Redis state back, so a level is never live without its audit event. `clear_log_level` deletes the field the same way. A clear with no override has nothing to do and records nothing.
2. Every process reads the hash on the announcement, after each (re)subscribe (a process that starts during an override picks it up) and every `RUNTIME_RELOAD_SECONDS`. It sets the levels on its stdlib loggers and resets loggers without an override to `NOTSET`, so they inherit `LOG_LEVEL`.
3. Each process reverts each override with its own timer when the TTL ends. This needs neither Redis nor an announcement. An expired field may stay in the hash until the key's TTL ends; readers skip it.

| Situation | Outcome |
|---|---|
| Redis is down when the change is made | nothing changes; the CLI prints "Redis is unreachable" and exits with 1, the admin API answers 503 `log_levels_unavailable` (its modules page still shows the kill switches, with `log_levels_available: false`) |
| Redis is down for a running process | its current levels stay and still revert on time; `logging.overrides_unavailable` (WARNING) |
| Redis refuses a command (for example a key of another type) | nothing changes; the CLI prints "Redis refused a command" and exits with 1 |
| A field that `set_log_level` did not write (unknown target, malformed value, expiry more than 1 h away) | ignored; `logging.invalid_override_ignored` or `logging.override_without_bound_ignored` (ERROR) |
| An evicting Redis (`allkeys-lru`) drops the hash | the processes revert at their next refresh, before the TTL ends; never longer than set |

The commands used (`TIME`, `HGET`, `HGETALL`, `HSET`, `HDEL`, `EXPIRE`, `MULTI`) work on every Redis version the boilerplate runs on, 7.0 included. Expiry per hash field (`HEXPIRE`) would have needed 7.4; owner decision 2026-12-11.

## Writing log events

```python
from app.core import get_logger

logger = get_logger(__name__)

logger.info("notes.word_count_stored", note_id=note_id, found=found)
```

- An event is a stable name, `area.action`, plus key-value fields. Do not write sentences or format values into the name.
- `user_id` is the only user context. Never log request bodies, query strings, `Authorization`, cookies, emails or usernames.
- Log an unexpected exception with `log_unexpected_error(logger, "area.event", exc)` or `error_type=type(exc).__name__`, never `error=str(exc)`: database and SMTP error text can contain user data. `log_unexpected_error` adds `error_type` and, for database errors, `db_error_type`, `sqlstate` and `constraint`, and no traceback for database errors.
- Do not log task arguments that hold anything but ids.

## Fields on every record

| Field | Source |
|---|---|
| `timestamp` | ISO 8601 |
| `level`, `logger` | stdlib level and logger name |
| `event` | the event name |
| `hostname`, `environment` | added to every record |
| `request_id` | bound by the request middleware for the request; the same value as the `X-Request-ID` header |
| `user_id` | bound by `CurrentUser` after authentication |

`http.access` carries `method`, `path` without the query string, `route` (the route template or `unmatched`), `status`, `duration_ms` and `client_ip` (from the ASGI scope; known gap: IPs are still logged, [Roadmap I5](roadmap.md#i5-observability)).

## Event names

The names that exist in the code (extracted from `src/app` on 2026-11-22; run `grep -rn 'logger\.' src/app` for the call sites):

| Area | Events |
|---|---|
| App | `app.startup`, `app.shutdown`, `app.shutdown_complete`, `app.unhandled_exception` |
| HTTP and health | `http.access`, `health.check_failed`, `rate_limit.fail_open` (at most once a minute per process, with `policy`, `error_type` and `suppressed`), `rate_limit.disabled` (startup, limits off outside `dev`/`unittest`) |
| Idempotency keys | `idempotency.replayed` (with `status`), `idempotency.outcome_unknown` (a retry found a committed key without response), `idempotency.response_not_stored` (with `reason`: `set_cookie`, `too_large`, `incomplete`, `uncommitted_changes`), `idempotency.store_failed`, `idempotency.key_row_lost` (a service rolled back on its success path), `idempotency.cleanup_done` (with `deleted`, `capped`; at warning level when the run stopped at its cap). Keys, scopes and bodies are never logged |
| Outbox | `outbox.no_subscriber` (with `topic`; error), `outbox.cleanup_done` (`outbox_deleted`, `inbox_deleted`), `relay.startup` (with `topics`), `relay.round_failed` (error type only; the relay retries) |
| Database and cache | `db.engine_creating`, `db.pool_init`, `db.pool_init_failed`, `db.pool_closed`, `cache.redis_connected`, `cache.connect_failed`, `cache.redis_closed` |
| Auth | `auth.user_registered`, `auth.register_conflict`, `auth.user_logged_in`, `auth.login_success`, `auth.login_failed`, `auth.login_attempt_unknown_user`, `auth.login_attempt_inactive_account`, `auth.login_attempt_locked_account`, `auth.password_confirmation_failed`, `auth.account_locked`, `auth.account_unlocked`, `auth.token_refreshed`, `auth.token_reuse_detected`, `auth.refresh_reuse_tolerated`, `auth.refresh_denied_account_disabled`, `auth.user_logged_out`, `auth.logout_all`, `auth.password_changed`, `auth.password_change_unchanged`, `auth.password_reset_unchanged`, `auth.password_rehashed`, `auth.password_reset_completed`, `auth.password_reset_refused_account_blocked`, `auth.email_change_requested`, `auth.email_change_conflict`, `auth.email_changed`, `auth.email_verified`, `auth.email_token_refused` (`reason`), `auth.verification_email_resent`, `auth.cleanup_done`, `auth.optional_auth_failed`, `jwt.decode_error`, `jwt.invalid_token`, `jwt.token_expired`. The password-login events carry `login_method` (`username` or `email`; `invalid` on `auth.login_attempt_unknown_user` for a name that is neither), never the name ([authentication.md](authentication.md#login-steps)) |
| Admin | `admin.login_succeeded`, `admin.login_failed`, `admin.login_rate_limited`, `admin.cross_site_request_rejected`, `admin.user_locked`, `admin.user_unlocked`, `admin.user_deactivated`, `admin.user_reactivated`, `admin.password_change_forced`, `admin.session_revoked` |
| Mail | `mail.configured`, `mail.not_configured`, `email.sent`, `email.not_sent` (with `reason`), `email.send_failed` |
| Tasks | `taskiq.heartbeat`, `taskiq.broker_unavailable`, `taskiq.broker_reconnected`, `task.skipped_module_disabled` (with `task_name`; warning) |
| Runtime flags and control channel | `runtime.reload_failed` (error), `runtime.invalid_setting_ignored`, `runtime.kill_switch_rollout_ignored`, `runtime.kill_switch_override_ignored` (with `setting` or `flag`; error), `control.announce_failed`, `control.channel_unavailable`, `control.unknown_kind` (warning), `control.handler_failed` (error) ([runtime-config.md](runtime-config.md)) |
| Runtime log levels | `logging.level_applied` (with `target`, `new_level`, `expires_in_seconds`), `logging.level_reverted` (with `target`), `logging.overrides_unavailable` (warning), `logging.invalid_override_ignored`, `logging.override_without_bound_ignored`, `logging.override_restore_failed` (error) ([Runtime log levels](#runtime-log-levels)) |

## Reading logs in development

`run.py dev` prints the coloured console output of the API, the worker and the scheduler into one terminal. In a container, read `docker service logs` or `docker logs`; each line is JSON. Filter by `request_id` to follow one request across the API and, through the token id, the worker.

## Testing log output

`caplog` captures the records; `log_events(caplog, "event.name")` in `tests/helpers.py` returns the structlog event dicts, and `log_text(caplog)` returns everything as text, tracebacks included. Tests such as `tests/unit/modules/auth/test_logging_hygiene.py` and `tests/integration/modules/auth/test_logging_hygiene.py` assert that no username, email or token reaches a log line.

## Not implemented yet

- Trace and span ids in log records, OTLP export ([Roadmap I5](roadmap.md#i5-observability); FastAPI's telemetry is switched off in `create_app()` because its log records would carry exception text).
- Hashing or dropping client IPs.
