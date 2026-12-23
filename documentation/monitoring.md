# Monitoring

The metrics, health endpoints and the monitoring stack of the backend. Form: reference, with an explanation of what is and is not wired. Logs are in [logging.md](logging.md).

## What exists today

| Signal | State |
|---|---|
| Metrics | Prometheus metrics of the API at `GET /metrics`, and of the worker on its own port |
| Health | `GET /health`, `GET /health/startup` and `GET /health/ready` |
| Logs | JSON on stdout, collected by Alloy and Loki ([logging.md](logging.md)) |
| Traces | **Not wired.** Tempo is deployed, but the application emits no spans ([Roadmap I5](roadmap.md#i5-observability); FastAPI's telemetry is switched off in `create_app()`) |
| Alert rules | **None defined** in the repository ([Roadmap I5](roadmap.md#i5-observability)) |

## API metrics

`GET /metrics` returns the Prometheus text exposition of `prometheus_client`'s default registry. It is mounted when `METRICS_ENABLED` is true, is not part of the OpenAPI document, is not counted as a request and is unauthenticated ([Roadmap I2](roadmap.md#i2-edge-traefik-v3): not routed publicly; the Swarm stack must not route it publicly). One process per container is assumed; several uvicorn workers in one container would need prometheus_client's multiprocess mode.

| Metric | Type | Labels | Defined in |
|---|---|---|---|
| `http_requests_total` | counter | `method`, `route`, `status` | `src/app/core/middleware.py` |
| `http_request_duration_seconds` | histogram (5 ms to 10 s buckets) | `method`, `route` | `src/app/core/middleware.py` |
| `app_info` | info | `name`, `version`, `environment` | `src/app/core/health.py` |
| `auth_login_failures_total` | counter | `reason`: `invalid_password`, `unknown_user`, `locked`, `inactive` | `src/app/modules/users/service/credentials.py` |
| `auth_lockouts_total` | counter | none | `src/app/modules/users/service/credentials.py` |
| `auth_refresh_token_reuse_total` | counter | none | `src/app/modules/auth/service/sessions.py` |
| `auth_refresh_token_reuse_tolerated_total` | counter | none; previous refresh tokens presented again within `REFRESH_TOKEN_REUSE_INTERVAL_SECONDS` that got a new pair | `src/app/modules/auth/service/sessions.py` |
| `authz_denied_total` | counter | `permission`; platform and organization permission checks that refused the caller, `permission_denied` and `mfa_required` alike. A non-member's 404 is not counted | `src/app/core/permissions/resolve.py` |
| `authz_resolve_seconds` | histogram (0.5 ms to 250 ms buckets) | `scope`: `platform`, `organization`; the time to resolve a user's effective permissions (the roles query and the union), once per check on the platform side and once per request on the organization side. A cache is introduced only when this shows a need ([permissions.md](permissions.md#what-the-check-does)) | `src/app/core/permissions/resolve.py`, `src/app/modules/organizations/service/_shared.py` |
| `rate_limit_rejections_total` | counter | `policy` (fixed names such as `auth.login.ip`) | `src/app/core/rate_limiting.py` |
| `rate_limit_fail_open_total` | counter | `policy`; requests let through unchecked because Redis was unreachable | `src/app/core/rate_limiting.py` |
| `idempotency_requests_total` | counter | `outcome`: `stored` (ran, response stored), `not_stored` (ran or refused; nothing stored), `replayed`, `in_use` (409), `outcome_unknown` (409, a lost result), `reused` (422), `invalid` (400) | `src/app/core/idempotency/guard.py` |
| `idempotency_cleanup_capped_total` | counter | none; hourly cleanup runs that stopped at their cap (100 batches of 1000 rows) with expired keys left; counted in the worker | `src/app/core/idempotency/cleanup.py` |
| `process_*`, `python_gc_*` | standard collectors | | `prometheus_client` |

- `route` is the route template (`/api/v1/users/me`, `/api/v1/notes/{note_id}`) or `unmatched`, so arbitrary request paths cannot create label values.
- `method` is limited to the standard HTTP methods plus `other`.
- There are no database-pool, cache or queue-length metrics yet ([Roadmap I5](roadmap.md#i5-observability)). Use `redis_exporter` for the stream backlog.

A module adds a metric by defining a `prometheus_client` metric at import and incrementing it from its service, as `auth` does. Define a label set with a fixed, small number of values.

## Worker metrics

taskiq's `PrometheusMiddleware` runs in the worker only and serves `GET /metrics` on `TASKIQ_METRICS_HOST`:`TASKIQ_METRICS_PORT` (default `127.0.0.1:9000`; a container sets `0.0.0.0` so the scraper on the monitoring network can reach it). Metrics, all with a `task_name` label (checked in the installed taskiq 0.13.0): `received_tasks`, `success_tasks`, `found_errors` (every failed attempt, retried ones included), `saved_results` and the `execution_time` histogram.

The worker adds one metric of its own, defined in `src/app/core/jobs/tracking.py` ([redis.md → Dead letters](redis.md#dead-letters)):

| Metric | Type | Labels | Meaning |
|---|---|---|---|
| `tasks_dead_lettered_total` | counter | `task_name`, `reason`: `failed`, `retries_exhausted`, `delivery_cap`, `expired` | task messages moved to the dead letters; above 0 needs a look, the admin's dead-letter page lists them |

The worker processes write to prometheus_client's multiprocess directory `PROMETHEUS_MULTIPROC_DIR` (default `<tmp>/taskiq-metrics`, set by `app.worker` before anything imports prometheus_client). The first process to bind the port serves the sum of all processes. The directory must start empty, which a fresh container does. On a shared Linux host the default is a predictable path in `/tmp` (known issue 20).

## Relay metrics

The outbox relay (`python -m app.relay`), which also runs the audit sealer, serves `GET /metrics` on `RELAY_METRICS_HOST`:`RELAY_METRICS_PORT` (default `127.0.0.1:9001`) from its own process registry; do not set `PROMETHEUS_MULTIPROC_DIR` for it.

| Metric | Type | Meaning |
|---|---|---|
| `outbox_oldest_unpublished_age_seconds` | gauge | age of the oldest message not yet sent; 0 when the outbox is empty. Growing means the relay or the broker is down |
| `outbox_messages_sent_total` | counter | messages sent |
| `job_dispatches_sent_total` | counter | admin replays, "run now" requests and manual starts sent ([outbox.md → Admin dispatches](outbox.md#admin-dispatches)) |
| `outbox_relay_errors_total` | counter | relay rounds that failed and were retried |
| `audit_unsealed_oldest_age_seconds` | gauge | age of the oldest audit event not yet chained; 0 when all are sealed. Above a minute means the sealer is down or failing |
| `audit_events_sealed_total` | counter | audit events chained |
| `audit_seal_errors_total` | counter | sealer rounds that failed and were retried |
| `audit_verify_failures_total` | counter | problems found when a closed audit day was verified; above 0 needs an investigation ([audit.md](audit.md#verifying)) |

Alert on the gauge above a minute and on a rising error counter ([Roadmap I5](roadmap.md#i5-observability)).

## Runtime flag metrics

The API, the worker and the relay each expose these on their own endpoint ([runtime-config.md](runtime-config.md#monitoring)):

| Metric | Type | Meaning |
|---|---|---|
| `runtime_snapshot_loaded_timestamp_seconds` | gauge | Unix time of the last successful load of runtime flags and settings; the worker reports its oldest process. Older than a few `RUNTIME_RELOAD_SECONDS` means the process serves stale values |
| `runtime_reload_errors_total` | counter | reloads that failed; the process keeps its last values |
| `tasks_skipped_module_disabled_total` | counter, `task_name`; worker only | task runs skipped because their module's kill switch was off |

## Health

| Endpoint | Meaning | Answer |
|---|---|---|
| `GET /health` | Liveness: the process serves requests; no I/O | `{"status": "ok"}` |
| `GET /health/startup` | Startup: no migration of this image is missing. The probe compares `alembic_version` with the scripts in `alembic/`, read relative to the working directory once per process. It answers 200 when the database is at the head, or ahead of it: a revision the image does not know means a newer image migrated it, and expand/contract migrations keep the older image working (rollback, rolling update). That case logs `health.schema_ahead`. Once it answered 200, the process does not check again | 200 `{"status": "ok", "checks": {"schema": "ok"}}`, or 503 with `"schema": "error"` while behind or unmigrated |
| `GET /health/ready` | Readiness: PostgreSQL `SELECT 1` and Redis `PING`, each bounded by `READINESS_TIMEOUT_SECONDS` (default 2 s) | 200 `{"status": "ok", "checks": {"database": "ok", "redis": "ok"}}`, or 503 with the failed check; never error text |

For Kubernetes, `/health/startup` is the startup probe, `/health` the liveness probe and `/health/ready` the readiness probe. Swarm has no startup probe: its healthcheck uses `start_period`, and the `Dockerfile` healthcheck calls `/health`.

Shutdown: on SIGTERM uvicorn first closes its listener, then waits up to `GRACEFUL_SHUTDOWN_SECONDS` for running requests, then runs the lifespan shutdown (checked in uvicorn 0.54 `Server.shutdown`). A process that is shutting down therefore accepts no new connection at all, and there is no moment in which readiness could answer 503. Keep `GRACEFUL_SHUTDOWN_SECONDS` below the orchestrator's kill delay; the proxy's retry covers the requests that hit a closed listener ([Roadmap I2](roadmap.md#i2-edge-traefik-v3)).

Open: the Swarm stack routes `/health/ready` publicly (known issue 19).

## Monitoring stack

`deployment/docker/monitoring/docker-compose.yml` runs Prometheus, Grafana, Loki, Tempo, Alloy, cAdvisor and the Postgres and Redis exporters; its own README lists the ports. `deployment/` is git-ignored in this repository, and the stack has not been updated for this release (deploy round):

- `prometheus.yml` scrapes the API with `metrics_path: '/metrics/'`; the application serves `/metrics` and must be scraped there.
- Prometheus reaches the API and the worker through `host.docker.internal`; [Roadmap I5](roadmap.md#i5-observability) moves it to Swarm service DNS.

## Example queries

These use the metric and label names above. They are standard PromQL and **untested** here (no Prometheus ran in this documentation pass).

```promql
# Requests per second by route
sum by (route) (rate(http_requests_total[5m]))

# Share of responses with a 5xx status
sum(rate(http_requests_total{status=~"5.."}[5m])) / sum(rate(http_requests_total[5m]))

# p95 latency by route
histogram_quantile(0.95, sum by (le, route) (rate(http_request_duration_seconds_bucket[5m])))

# Refused logins by reason
sum by (reason) (rate(auth_login_failures_total[5m]))

# Requests refused by a rate limit, by policy
sum by (policy) (rate(rate_limit_rejections_total[5m]))

# Rate limits not enforced because Redis failed (alert on > 0; pair it with an
# alert on Redis used_memory, since eviction resets limits without this signal)
sum(increase(rate_limit_fail_open_total[5m]))

# Requests whose result was lost after their commit (alert on > 0: a crash,
# a failed store or a 5xx after a write; see logs idempotency.store_failed)
sum(increase(idempotency_requests_total{outcome="outcome_unknown"}[1h]))

# The idempotency cleanup hit its cap in two hourly runs within 3 h: keys
# arrive faster than 100,000 an hour, so expired rows (and the personal data
# in stored responses) outlive core.idempotency_retention_hours
increase(idempotency_cleanup_capped_total[3h]) >= 2

# Task messages that failed for good in the last hour, by task and reason
sum by (task_name, reason) (increase(tasks_dead_lettered_total[1h]))

# Any reuse of a rotated refresh token
increase(auth_refresh_token_reuse_total[1h]) > 0

# Tolerated reuses of a previous refresh token per hour: a panel, not an
# alert yet; the normal rate depends on the clients' networks. A jump means
# lost refresh answers (network, proxy timeouts) or stolen previous tokens
increase(auth_refresh_token_reuse_tolerated_total[1h])
```

## Related

- [logging.md](logging.md): events and fields.
- [redis.md](redis.md): the worker, scheduler and retries.
- [ADR 0005](adr/0005-single-asgi-request-middleware.md): the request middleware that records the HTTP metrics.
