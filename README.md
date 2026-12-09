# API Backend Boilerplate

A module boilerplate for REST APIs on **FastAPI**, **PostgreSQL**, **Redis** and **Python 3.14**. A stable **core** ships user accounts, authentication and sessions, background jobs, caching, structured logging, metrics and a Docker Swarm deployment. It contains **no business features**: you build an app by adding modules and you do not edit the core.

> **Status (2026-11-22):** the 2026-11 cleanup is finished (core and modules, RFC 9457 errors under `/api/v1`, reliable background jobs, strict ruff, mypy and pyright, documentation). Still open: the frontend migration to the new API contract, the update of the Swarm files under `deployment/` (the deploy round), and the security and reliability items in the [Roadmap](#roadmap) and [Known issues](#known-issues). Treat `main` as a boilerplate under review, not as a release.

Conventions for contributors and coding agents are in [AGENTS.md](AGENTS.md). Read it before you change code.

## Contents

1. [What you get](#what-you-get)
2. [Quick start](#quick-start)
3. [Project layout](#project-layout)
4. [How it fits together](#how-it-fits-together)
5. [Design decisions](#design-decisions)
6. [Configuration](#configuration)
7. [Commands](#commands)
8. [Testing](#testing)
9. [Deployment](#deployment)
10. [Documentation](#documentation)
11. [Roadmap](#roadmap)
12. [Known issues](#known-issues)
13. [Open decisions](#open-decisions)
14. [Standards and references](#standards-and-references)

## What you get

Versions are the locked ones in `uv.lock`.

| Area | Implemented today |
|---|---|
| Framework | FastAPI 0.163 on Starlette 1.10, Pydantic 2.14, fully async: SQLAlchemy 2.1 with psycopg 3, redis-py 8 |
| Modules | A `Module` dataclass and one tuple, `MODULES`; an app adds modules and never edits the core ([ADR 0001](documentation/adr/0001-core-and-module-contract.md), [ADR 0008](documentation/adr/0008-module-layout-and-users-auth-split.md), guide: [modules.md](documentation/modules.md)) |
| Users | Built-in `users` module: `GET` and `PATCH /api/v1/users/me`, the `CurrentUser` and `OptionalUser` dependencies |
| Auth | Built-in `auth` module: register, login (OAuth2 password form), refresh with rotation and reuse detection (a lost refresh answer is tolerated once within 15 s), logout and logout-all, email verification, password reset, password and email change, a forced password change as a restricted session, account lockout, rate limits per address, account, email address, user and session, audit log ([authentication.md](documentation/authentication.md)) |
| API contract | Everything under `/api/v1`, plain typed responses, RFC 9457 `application/problem+json` errors with a stable `code` ([ADR 0002](documentation/adr/0002-rfc9457-errors-plain-responses-api-v1.md), frontend view: [backend-contract.md](../frontend/documentation/backend-contract.md)) |
| Data | PostgreSQL 18, Alembic migrations (async `env.py`, post-write ruff hooks), model mixins for UUIDv7 primary keys and `timestamptz` columns, deterministic constraint names, enums as checked VARCHAR values ([ADR 0012](documentation/adr/0012-schema-conventions-uuidv7-value-enums-usernames.md)) |
| Caching | `@cached(ttl, key)` and `invalidate(pattern)` on Redis (cashews, JSON values), `RedisDep` for direct access ([redis.md](documentation/redis.md)) |
| Request limits | `rate_limit(...)` and `hit(...)`: sliding-window rate limits on Redis with 429 and `Retry-After`, keys stored only as HMACs; a request body limit with 413 ([ADR 0013](documentation/adr/0013-rate-limiting-in-the-app-on-redis.md)) |
| Safe retries | `Idempotency-Key` on every route that creates something or has a side effect: a module marks a route with `Idempotent`; the key row commits in the request's own transaction, a retry gets the stored response ([ADR 0014](documentation/adr/0014-idempotency-keys-in-postgres-same-transaction.md), [api.md](documentation/api.md#idempotency-keys)) |
| Background jobs | taskiq 0.13 on a Redis stream with acknowledgements, delayed retries, a cron scheduler, a database session per task, transactional mail tasks |
| Observability | structlog JSON logs on stdout with request IDs, Prometheus metrics at `/metrics`, `/health` and `/health/ready` ([logging.md](documentation/logging.md), [monitoring.md](documentation/monitoring.md)) |
| Admin | sqladmin panel at `/admin`: read-only users, sessions and audit log; every change is an audited action through the auth services; on by default only in `dev` |
| Tooling | uv, ruff (strict rule set), mypy strict and pyright strict as type gates, pytest with Testcontainers, multi-stage Dockerfile |
| Deployment | Docker Swarm stack with Traefik and a monitoring stack in `deployment/` (git-ignored in this repository) |

## Quick start

### Prerequisites

- [uv](https://docs.astral.sh/uv/) (verified with 0.13.8). It installs Python 3.14 for you.
- Docker Desktop or Docker Engine, for Postgres, Redis and the integration tests.
- Git.

### 1. Install

```bash
git clone <repo-url> backend
cd backend
uv python install 3.14
uv sync
```

`uv sync` creates `.venv` and installs the locked dependencies, the `dev` group (test and lint tools) included.

### 2. Start Postgres and Redis

```bash
docker compose -f compose.dev.yaml up -d --wait
```

`compose.dev.yaml` starts Postgres 18 and Redis 7 on `127.0.0.1:5432` and `127.0.0.1:6379`, with the public development credentials that match the defaults in `Settings`. Never use it outside a developer machine. If a port is taken, set `DEV_POSTGRES_PORT` or `DEV_REDIS_PORT` for the command and change `DATABASE_URL`, `CACHE_PORT` and the `TASKIQ_*_URL` values in `.env.local`. Stop with `docker compose -f compose.dev.yaml down`; add `-v` to delete the data.

### 3. Configure

Copy the template:

```bash
cp .env .env.local          # PowerShell: Copy-Item .env .env.local
```

`.env` is the tracked reference of every variable. Each active line holds the default from `Settings`, which matches `compose.dev.yaml`. Commented out are `ENVIRONMENT` (process environment only), `APP_VERSION` (the installed package version), the secrets and the settings that are unset by default (Redis password, mail account). An unedited copy therefore changes nothing for `run.py dev`, and it gives Alembic the `DATABASE_URL` it needs: Alembic builds no `Settings` and reads only that variable. `tests/unit/core/test_env_template.py` proves both.

`.env.local` is git-ignored and read only when `ENVIRONMENT=dev` (`python run.py dev`, or `ENVIRONMENT=dev` for Alembic). Change the values you need there. A real environment variable always wins over `.env.local`. Every other environment expects variables injected by the runtime (Docker, Swarm, CI).

### 4. Migrate and run

```bash
ENVIRONMENT=dev uv run alembic upgrade head      # PowerShell: $env:ENVIRONMENT = "dev"; uv run alembic upgrade head
uv run python run.py dev
```

Without `ENVIRONMENT=dev`, Alembic ignores `.env.local` and stops with "DATABASE_URL is not set" unless you export `DATABASE_URL`.

**Database created before 2026-11-22?** The migrations were replaced by one baseline revision on that day, so an older local database is stamped with a revision that no longer exists, and Alembic stops with "Can't locate revision". Delete it with `docker compose -f compose.dev.yaml down -v` (a natively installed PostgreSQL: `DROP DATABASE` and `CREATE DATABASE`), start it again and migrate ([database.md → Revisions](documentation/database.md#revisions)). Do not `alembic stamp` it onto the baseline: its schema is not the baseline's.

`run.py dev` sets `ENVIRONMENT=dev` and starts three processes:

| Process | What it does |
|---|---|
| API | uvicorn on `http://localhost:8000` |
| taskiq worker | runs background tasks (mail, cleanup) |
| taskiq scheduler | sends cron tasks and delayed retries; without it a failed task is never retried ([ADR 0009](documentation/adr/0009-taskiq-redis-stream-broker-and-delayed-retries.md)) |

`run.py` stops the worker and the scheduler when you stop it.

**Windows.** psycopg cannot run on Windows' default `ProactorEventLoop`. `run.py` starts uvicorn on a `SelectorEventLoop`, and it starts the worker as `python -m app.worker`, one process on a `SelectorEventLoop`, instead of the `taskiq worker` CLI. `TASKIQ_WORKERS` therefore has no effect there. According to the comment in `src/app/core/database.py`, `fastapi dev` works too and `fastapi run` needs `--workers 2` or more (untested here).

| URL | Purpose |
|---|---|
| http://localhost:8000/docs | Swagger UI (off in `prod`) |
| http://localhost:8000/redoc | ReDoc (off in `prod`) |
| http://localhost:8000/health | Liveness |
| http://localhost:8000/health/ready | Readiness (PostgreSQL and Redis) |
| http://localhost:8000/metrics | Prometheus metrics |
| http://localhost:8000/admin | Admin panel (mounted by default only in `dev`; `admin` / `admin` by default) |

To add your own feature, follow [documentation/modules.md](documentation/modules.md).

## Project layout

```
backend/
├── run.py                     # launcher: python run.py [dev|unittest] [--host] [--port] [--reload]
├── pyproject.toml             # dependencies, uv groups, ruff, mypy, pyright, pytest, coverage
├── uv.lock                    # locked dependency graph (commit it)
├── compose.dev.yaml           # local Postgres 18 and Redis 7
├── Dockerfile                 # multi-stage build, non-root runtime
├── .env                       # tracked template; copy to .env.local (git-ignored)
├── alembic.ini, alembic/      # migrations (async env.py, ruff post-write hooks)
├── src/app/
│   ├── main.py                # create_app(): middleware, routers of MODULES, lifespan
│   ├── worker.py              # taskiq worker and scheduler root (python -m app.worker)
│   ├── core/                  # infrastructure; public facade in __init__.py (__all__)
│   │   ├── config.py          # Settings, get_settings, SettingsDep, startup guard
│   │   ├── database.py        # engine, session factory, DbSession, Base, utcnow
│   │   ├── errors.py          # AppError family, RFC 9457 handlers, DB error details
│   │   ├── security.py        # JWT, Argon2 password hashing, token hashing, derived keys
│   │   ├── middleware.py      # request id, access log, HTTP metrics, security headers
│   │   ├── idempotency.py     # Idempotency-Key guard, idempotency_keys table, cleanup task
│   │   ├── health.py          # /health, /health/ready, /metrics
│   │   ├── cache.py           # RedisDep, cached, invalidate
│   │   ├── rate_limiting.py   # rate_limit, hit, by_ip
│   │   ├── tasks.py           # task decorator, TaskDbSession, broker, retry, scheduler
│   │   ├── mail.py            # fastapi-mail wrapper, send_templated_email
│   │   ├── logging.py         # structlog setup, get_logger
│   │   ├── module.py          # the Module contract
│   │   ├── admin.py           # sqladmin factory, CSRF guard, action helpers
│   │   └── templates/         # base.html, the email layout
│   └── modules/
│       ├── __init__.py        # MODULES: the registered modules
│       ├── users/             # User model, profile routes, CurrentUser, OptionalUser, Idempotent
│       └── auth/              # credentials, sessions, tokens, audit log, flows, admin views
├── tests/
│   ├── helpers.py             # shared test helpers
│   ├── unit/                  # no Docker: core/, modules/<name>/
│   └── integration/           # Testcontainers: core/, contract/, modules/<name>/, admin/
├── deployment/docker/         # Swarm stack, monitoring, network (git-ignored, see Deployment)
└── documentation/             # topic pages and ADRs
```

A module uses only these file names, and only those it needs: `__init__.py`, `router.py`, `schemas.py`, `service.py`, `crud.py`, `models.py`, `dependencies.py`, `errors.py`, `tasks.py`, `admin.py` and a `templates/` folder. `service` and `crud` may also be packages, split by use case or table ([ADR 0018](documentation/adr/0018-service-and-crud-packages.md)). A unit test enforces this. The rules are in [AGENTS.md → Module layout](AGENTS.md#module-layout).

## How it fits together

- **Core and modules.** Imports point one way: `core ← users ← auth ← your modules`. A module imports infrastructure from `app.core` only. `create_app()` mounts every module router under `API_PREFIX`; the worker imports each module's tasks and Alembic each module's models. Details: [general-structure.md](documentation/general-structure.md).
- **Requests.** One pure-ASGI middleware ([ADR 0005](documentation/adr/0005-single-asgi-request-middleware.md)) sets the request id and the security headers, writes the access log and records the HTTP metrics. A route calls one service function; the service owns the transaction.
- **Errors.** Services raise `AppError` subclasses. Handlers render them as RFC 9457 problem responses with a `code` and the `request_id` ([api.md](documentation/api.md)).
- **Background work.** The API enqueues taskiq tasks after the commit; a worker runs them. Task arguments hold row ids only ([redis.md](documentation/redis.md)).
- **Identity.** Passwords use Argon2id, access tokens are short-lived JWTs, refresh tokens are opaque and live only in Postgres ([authentication.md](documentation/authentication.md)).

## Design decisions

Larger decisions have an ADR in [documentation/adr/](documentation/adr/README.md).

| Decision | Choice | Why | Alternatives considered |
|---|---|---|---|
| Concurrency | async end to end, no sync DB or Redis calls | FastAPI and uvicorn are ASGI; one blocking call stalls the event loop | sync SQLAlchemy with a thread pool |
| Extension model | `Module` dataclass and an explicit `MODULES` tuple ([ADR 0001](documentation/adr/0001-core-and-module-contract.md), [0008](documentation/adr/0008-module-layout-and-users-auth-split.md)) | an app adds modules and never edits the core; one place lists them | auto-discovery, router-only list |
| API contract | `/api/v1`, plain responses, RFC 9457 errors ([ADR 0002](documentation/adr/0002-rfc9457-errors-plain-responses-api-v1.md)) | a standard error format; no envelope to unwrap | success/error envelope |
| Package manager | `uv` with a committed `uv.lock` | reproducible installs, fast CI and Docker builds, PEP 735 groups | pip-tools, Poetry |
| Python | 3.14 | bugfix phase, full wheel coverage, deferred annotations | 3.13 (security-only from 2026-10), 3.15 (too new for all wheels) |
| Database driver | psycopg 3 (async) | one maintained driver for the app, Alembic and the test harness | asyncpg |
| Password hashing | `argon2-cffi` Argon2id; parameters from `Settings`, run in a thread pool behind a concurrency limiter, rehash on login | OWASP first choice; defaults exceed the OWASP minimum (m=19 MiB, t=2) | bcrypt (72-byte limit), passlib (unmaintained) |
| JWT | `PyJWT[crypto]`, HS256 pinned in code; `iss`, `aud` and the `typ` header `at+jwt` required and checked | maintained; a fixed algorithm list prevents algorithm confusion; explicit typing and audience (RFC 8725, RFC 9068) | python-jose (unpatched critical CVE) |
| Refresh tokens | opaque, hashed at rest, rotated on every use, family-based reuse detection with a short reuse interval for the previous token ([ADR 0015](documentation/adr/0015-refresh-token-reuse-interval.md)), HttpOnly `__Secure-` cookie with `SameSite=Strict`, Postgres only | OAuth 2.1 and RFC 9700 guidance; one atomic `UPDATE ... RETURNING` is the only gate | JWT refresh tokens, a Redis mirror |
| ORM and migrations | SQLAlchemy 2 async with `expire_on_commit=False`; Alembic with an async `env.py`, run as a separate step before rollout | typed, mature, autogenerate; never migrate at import time | SQLModel, app-startup migrations |
| Primary keys | UUIDv7 generated in the application (`UUIDPrimaryKey` mixin; [ADR 0012](documentation/adr/0012-schema-conventions-uuidv7-value-enums-usernames.md)) | safe to expose, mergeable across environments, time-ordered inserts into the key index | UUIDv4 (random index writes), PostgreSQL `uuidv7()` (id unknown before the flush), bigint identity (enumerable) |
| Cache | cashews behind `@cached` / `invalidate`, JSON values ([ADR 0003](documentation/adr/0003-caching-via-cached-decorator.md)) | maintained; caches return values, not responses; nothing is unpickled | fastapi-cache2 (dormant), an ETag middleware |
| Rate limiting | in the app, a core helper on cashews' atomic sliding-window log in Redis; fail-open with a metric when Redis is down ([ADR 0013](documentation/adr/0013-rate-limiting-in-the-app-on-redis.md)) | limits per account, email address and session family, which a proxy cannot see; no new dependency | the `limits` library (pins redis-py below 8), proxy only |
| Idempotency keys | a core route dependency; the key row in PostgreSQL, inserted in the request's own transaction, parallel requests wait on its unique index (500 ms, then 409); responses stored after the route ([ADR 0014](documentation/adr/0014-idempotency-keys-in-postgres-same-transaction.md)) | a request never runs twice, also after a crash: the key and the business change commit together | Redis lock and TTL store, Postgres plus a Redis lock |
| Background jobs | taskiq on a Redis stream with acknowledgements ([ADR 0009](documentation/adr/0009-taskiq-redis-stream-broker-and-delayed-retries.md), [0010](documentation/adr/0010-token-emails-rekeyed-in-the-worker.md)) | async-native, FastAPI-style dependencies, cron via labels, at-least-once delivery | Celery (no async tasks), arq (maintenance only) |
| Logging | structlog over stdlib, to stdout only ([ADR 0004](documentation/adr/0004-logging-stdout-only.md)) | third-party loggers share one pipeline; a collector reads the container output | loguru, application-side export |
| Metrics | `prometheus_client` default registry | pull model, Grafana-native, process and GC metrics included | push to OTLP only |
| Email | `fastapi-mail` and Jinja2 templates, sent from tasks | never block a request on SMTP | synchronous send in the handler |
| Admin | `sqladmin`, read-only views with audited actions ([ADR 0006](documentation/adr/0006-slim-admin-via-services.md)) | support staff need to lock and unlock users without raw writes | custom admin, none |
| Testing | unit tests without Docker, integration tests on real Postgres and Redis ([ADR 0007](documentation/adr/0007-test-split-unit-integration.md)) | fast loop for pure logic; catches SQL, migration and cookie behaviour that mocks hide | mocked repositories, a backend e2e suite |
| Deployment | Docker Swarm with Traefik | matches current infrastructure; Kubernetes kept open (D11) | Kubernetes, bare uvicorn |
| Scope | no business features | the repository is a boilerplate; domain code goes into modules | a sample "items" CRUD |

## Configuration

Every setting is an environment variable read by `Settings` (`src/app/core/config.py`). `ENVIRONMENT` is required and has no default. `.env.local` is read only for `dev`. Priority: environment variables, then `.env.local` (`dev` only), then the defaults below. Validation errors never print values.

`ENVIRONMENT` selects behaviour:

| Value | API docs | Log format | `.env.local` | Notes |
|---|---|---|---|---|
| `dev` | on | coloured console | read | `run.py dev` also starts the worker and scheduler; admin panel on by default |
| `unittest` | on | JSON | ignored | test suite; startup guard off |
| `test`, `stage` | on | JSON | ignored | the runtime injects variables; startup guard on |
| `prod` | off | JSON | ignored | startup guard on; admin panel only with `ADMIN_ENABLED=true` |

**Startup guard** (every environment except `dev` and `unittest`). The application refuses to start, and names the offending variables, when `JWT_SECRET_KEY` is the public default or shorter than 32 characters, when `JWT_ISSUER` or `JWT_AUDIENCE` is the public default `api`, when `FRONTEND_URL` is the development default or not `https`, when `FORWARDED_ALLOW_IPS` trusts every peer (`*`, `0.0.0.0/0` or `::/0`: every client could then choose its own address for the rate limits and the logs), or, with the admin panel enabled, when `ADMIN_PASSWORD` or `ADMIN_SECRET_KEY` is a default or shorter than 32 characters.

**App**

| Variable | Default | Notes |
|---|---|---|
| `ENVIRONMENT` | required | `dev`, `test`, `stage`, `prod`, `unittest` |
| `APP_NAME` | `api` | OpenAPI title, `app_info` metric and the mail templates' `app_name` |
| `APP_DESCRIPTION` | `API Description` | OpenAPI description |
| `APP_VERSION` | installed package version | `[project].version` in `pyproject.toml` is the only source; `0.0.0+unknown` without installed metadata |
| `API_PREFIX` | `/api/v1` | Path prefix of every module router and of the refresh cookie path (`<API_PREFIX>/auth`). Empty, or segments of `[A-Za-z0-9._~-]` without a trailing slash. `/`, `/health`, `/health/ready` and `/metrics` stay unprefixed |
| `FRONTEND_URL` | `http://localhost:5173` | Base of the links in emails: `http(s)://host[:port][/path]`, no userinfo, query or fragment; a trailing slash is ignored. Guarded outside `dev`/`unittest` |
| `FRONTEND_VERIFY_EMAIL_PATH` | `/user/email-bestaetigen` | Frontend page of the verification and email-change links, appended to `FRONTEND_URL` with `?token=`. Absolute path of non-empty segments, no scheme, host, query or fragment |
| `FRONTEND_RESET_PASSWORD_PATH` | `/user/passwort-zuruecksetzen` | The same for the password-reset link |
| `CORS_ORIGINS` | `["http://localhost:5173"]` | JSON list of browser origins allowed with credentials. `*` and values with a path are refused in every environment |
| `HOST` | `0.0.0.0` | Bind address |
| `PORT` | `8000` | Bind port |
| `FORWARDED_ALLOW_IPS` | `127.0.0.1` | Comma-separated proxy addresses whose `X-Forwarded-For` and `-Proto` uvicorn trusts. Set it to the reverse proxy's addresses, or every client IP is the proxy's, and every per-address rate limit counts all clients together. `*` and catch-all networks are refused outside `dev`/`unittest` |
| `MAX_REQUEST_BODY_BYTES` | `1048576` | `1024..104857600`. Largest request body; a larger declared `Content-Length` or a longer chunked body gets 413 `content_too_large` |

**Database** (psycopg 3). Pool values are per process: every API process and every taskiq worker process has its own pool, so size PostgreSQL's `max_connections` for both.

| Variable | Default | Notes |
|---|---|---|
| `DATABASE_URL` | `postgresql+psycopg://postgres:postgres@localhost:5432/api` | `postgresql://` and `postgres://` are rewritten to `postgresql+psycopg://`; any other driver, `+asyncpg` included, is refused |
| `DB_CONNECT_TIMEOUT` | `10` | Seconds to open one connection; `>= 2` |
| `DB_POOL_SIZE` | `10` | Connections kept per process |
| `DB_MAX_OVERFLOW` | `20` | Extra connections per process under load |
| `DB_POOL_TIMEOUT` | `30` | Seconds to wait for a free connection |
| `DB_POOL_RECYCLE` | `1800` | Seconds after which a connection is replaced |

**Redis, cache and taskiq.** The broker's Redis must not evict keys (`noeviction`).

| Variable | Default | Notes |
|---|---|---|
| `CACHE_HOST` / `CACHE_PORT` / `CACHE_DB` | `localhost` / `6379` / `0` | Redis for `RedisDep`, `@cached` and the rate-limit counters |
| `CACHE_PASSWORD` | unset | Redis password |
| `CACHE_MAX_CONNECTIONS` | `10` | Connection cap of each of the three pools per process: the Redis client, the cache and the rate-limit store |
| `TASKIQ_BROKER_URL` | `redis://localhost:6379/1` | Task stream and retry schedules |
| `TASKIQ_RESULT_BACKEND_URL` | `redis://localhost:6379/2` | Task results (1 h TTL, JSON) |
| `TASKIQ_WORKERS` | `2` | `1..64`. Worker processes started by `run.py dev` (always one on Windows) |
| `TASKIQ_METRICS_HOST` | `127.0.0.1` | IP address or hostname of the worker's Prometheus endpoint. A container sets `0.0.0.0` |
| `TASKIQ_METRICS_PORT` | `9000` | `1..65535` |
| `TASKIQ_RETRY_COUNT` | `3` | `0..10`. Retries after the first run of a task that raises `TransientTaskError` |
| `TASKIQ_RETRY_DELAY_SECONDS` | `60` | `30..3600`. Wait before each retry, plus up to 1 s jitter and up to the scheduler's update interval |

The worker also reads `PROMETHEUS_MULTIPROC_DIR` (not a setting; default `<tmp>/taskiq-metrics`), where its processes write their metrics. The directory must start empty.

**Authentication**

| Variable | Default | Notes |
|---|---|---|
| `JWT_SECRET_KEY` | public placeholder | **Secret.** Guarded outside `dev`/`unittest`: not the default, at least 32 characters. Use a 256-bit random value. The algorithm is HS256, pinned in code |
| `JWT_ISSUER` | `api` | Claim `iss` of the access tokens, compared exactly on decode. No whitespace, at most 255 characters. Guarded outside `dev`/`unittest`: not the default; for example the API's public base URL. A change invalidates every access token (clients refresh) |
| `JWT_AUDIENCE` | `api` | Claim `aud`, compared exactly; a token with another value or a list is refused. Same rules and guard as `JWT_ISSUER` |
| `ACCESS_TOKEN_EXPIRE_MINUTES` | `15` | |
| `REFRESH_TOKEN_EXPIRE_DAYS` | `30` | Also the refresh cookie's `Max-Age` (never past the family's end) |
| `REFRESH_TOKEN_REUSE_INTERVAL_SECONDS` | `15` | `0..60`, `0` switches it off. Seconds after a rotation in which the previous refresh token may be presented once more (a refresh answer lost in transit) and gets a new pair instead of the family's revocation ([ADR 0015](documentation/adr/0015-refresh-token-reuse-interval.md)) |
| `SESSION_MAX_LIFETIME_DAYS` | `90` | `1..365`, at least `REFRESH_TOKEN_EXPIRE_DAYS`. Absolute lifetime of a login: refreshing never extends a session past it ([authentication.md](documentation/authentication.md#tokens)) |
| `ARGON2_TIME_COST` | `3` | `>= 2` (OWASP minimum), validated in every environment |
| `ARGON2_MEMORY_KIB` | `65536` | `>= 19456` (OWASP minimum) |
| `ARGON2_PARALLELISM` | `4` | `>= 1` |
| `PASSWORD_HASH_CONCURRENCY` | `4` | `>= 1`. Concurrent Argon2 operations per process (the bound is N × this value with N processes); each needs `ARGON2_MEMORY_KIB` of RAM |
| `LOGIN_MAX_ATTEMPTS` | `5` | `1..100` (NIST SP 800-63B-4 3.2.2). Consecutive failed password logins that set a timed lock |
| `LOGIN_LOCKOUT_SECONDS` | `900` | `1..86400`. Length of the timed lock |
| `RATE_LIMIT_ENABLED` | `true` | Switches every rate limit off when `false`; for diagnosis only. The limits themselves are in code next to the routes ([api.md](documentation/api.md#limits)) |
| `AUTH_CLEANUP_RETENTION_DAYS` | `30` | `1..365`. Days that ended sessions and closed email tokens are kept before the nightly cleanup deletes them; a session counts as ended when its family has ended |
| `IDEMPOTENCY_RETENTION_HOURS` | `24` | `1..168`. Hours an `Idempotency-Key` and its stored response are kept; the hourly task `maintenance.idempotency_cleanup` deletes them within the next hour. Stored responses can hold personal data ([database.md](documentation/database.md#schema-idempotency_keys-core)) |

**Mail.** Without server, sender, username and password the mail tasks send nothing and log `email.not_sent` (`reason=mail_not_configured`).

| Variable | Default | Notes |
|---|---|---|
| `MAIL_SERVER` | unset | SMTP host |
| `MAIL_PORT` | `587` | |
| `MAIL_STARTTLS` | `true` | |
| `MAIL_USERNAME` | unset | |
| `MAIL_PASSWORD` | unset | **Secret** |
| `MAIL_FROM` | unset | Sender address |

**Admin panel**

| Variable | Default | Notes |
|---|---|---|
| `ADMIN_ENABLED` | unset | Unset means enabled only in `dev`. Set `true` to mount the panel elsewhere; the Swarm stack sets `false` |
| `ADMIN_USERNAME` | `admin` | |
| `ADMIN_PASSWORD` | `admin` | **Secret.** Guarded when the panel is enabled outside `dev`/`unittest`: not the default, at least 32 characters |
| `ADMIN_SECRET_KEY` | public placeholder | **Secret.** Signs the admin session; the same guard as `ADMIN_PASSWORD` |

**Logging, metrics and health**

| Variable | Default | Notes |
|---|---|---|
| `LOG_LEVEL` | `INFO` | Logs go to stdout only. taskiq's loggers never go below `INFO` |
| `ACCESS_LOG_ENABLED` | `true` | The `http.access` event |
| `METRICS_ENABLED` | `true` | Mounts `GET /metrics` and records the HTTP metrics |
| `READINESS_TIMEOUT_SECONDS` | `2.0` | `> 0`, `<= 30`. Bound for each check of `GET /health/ready` |

Secrets never go into git. `.env` is a template, `.env.local` is git-ignored. A new setting goes into `config.py`, the `.env` template and these tables ([AGENTS.md → Definition of done](AGENTS.md#definition-of-done)). More on environments and secrets: [environment.md](documentation/environment.md).

## Commands

Run all commands from `backend/`. These are the gates; all of them must pass before a change is done.

```bash
uv run ruff check src tests run.py alembic           # lint
uv run ruff format --check src tests run.py alembic  # formatting
uv run mypy                                          # types, strict (src and tests)
uv run pyright                                       # second type gate, strict
uv run pytest                                        # full suite and coverage gate; needs Docker
uv audit --frozen                                    # known vulnerabilities of the locked dependencies
uv lock --check                                      # uv.lock matches pyproject.toml
```

More commands:

```bash
uv run ruff format src tests run.py alembic          # format; pass explicit paths, ruff also formats Markdown code blocks
uv run pytest tests/unit --no-cov                    # fast loop without Docker (a unit-only run cannot reach the coverage gate)
uv run pytest tests/integration -k "refresh" -x      # a subset
uv run ty check                                      # informational only (ADR 0011), not a gate
uv run alembic upgrade head                          # apply migrations to your local database
uv run alembic revision --autogenerate -m "add_x"    # new migration; ruff fixes and formats it, then review it
docker build -t api:latest .                         # image
```

Use `uv run ...`; never `pip install` or activate a virtualenv by hand. If `.venv` is broken, run `uv sync --reinstall`.

## Testing

- **Unit tests** (`tests/unit/`) need no Docker and run in seconds. If the code under test needs no database or Redis, it is a unit test.
- **Integration tests** (`tests/integration/`) use `TestClient` against Postgres and Redis Testcontainers. The schema comes from Alembic. The autouse `clean_db` fixture truncates every table before each test. Tasks run in-process, so a failing task fails the test.
- **Helpers** live in `tests/helpers.py`: `register`, `login`, `bearer`, `register_and_login`, the `Db` SQL helper, `run_task`, `log_events`, the `captured_emails` fixture's `CapturedEmails` and more. Add a shared helper there instead of copying one into a test module.
- **OpenAPI snapshot.** `tests/unit/core/openapi_snapshot.json` is the committed API contract. After an intended contract change, regenerate it and review the diff: `UPDATE_OPENAPI_SNAPSHOT=1 uv run pytest tests/unit/core/test_openapi_contract.py`.
- **Coverage.** `pytest` adds `--cov` through `addopts`; the threshold (`fail_under` in `[tool.coverage.report]`) applies to the full run.

The strategy, fixtures and examples are in [documentation/testing.md](documentation/testing.md); the decision is [ADR 0007](documentation/adr/0007-test-split-unit-integration.md).

## Deployment

**Image.** `docker build -t api:latest .` builds two stages on `python:3.14-slim`: the builder runs `uv sync --frozen --no-dev` and installs the package, the runtime copies the virtualenv and the rest of the build context and runs as `appuser`. The entry point is `python run.py`; `ENVIRONMENT` must be injected. Hardening (digest-pinned base, cache mounts, read-only root file system) is Roadmap Phase 6.

**Swarm stack.** `deployment/docker/api/docker-compose.yml` defines Traefik v2.11, Postgres 16, Redis 7, a one-shot `migrate` service, three API replicas, two taskiq workers, one scheduler and the taskiq dashboard. `deployment/docker/monitoring/` holds Prometheus, Grafana, Loki, Tempo, Alloy and the exporters. `deployment/` is git-ignored in this repository, and it has not been updated for the `/api/v1` contract yet: the deploy round is a separate task (known issues 19 and 20, Roadmap Phase 2 and 6). The commands are:

```bash
docker swarm init                      # once
docker network create -d overlay --attachable monitoring
docker build -t api:latest .
docker stack deploy -c deployment/docker/api/docker-compose.yml --with-registry-auth prod
docker stack rm prod
```

Export `JWT_SECRET_KEY` in the shell that runs `docker stack deploy`; `docker stack deploy` does not read `.env`. The compose file fails the deploy when the value is missing. Set `DB_PASSWORD` and `REDIS_PASSWORD` the same way. The stack sets `ADMIN_ENABLED=false`. These commands are untested in this documentation pass: agents never deploy.

## Documentation

| Page | What it covers |
|---|---|
| [modules.md](documentation/modules.md) | How-to: add a module, with a complete example |
| [module-features.md](documentation/module-features.md) | How-to: pagination, rate limits, idempotent routes and other features a module route can use |
| [general-structure.md](documentation/general-structure.md) | Architecture: composition roots, lifespan, request lifecycle, topology |
| [api.md](documentation/api.md) | Reference: routes, error format, status codes, response conventions |
| [authentication.md](documentation/authentication.md) | Authentication design, endpoints, locks, sessions, security posture |
| [database.md](documentation/database.md) | Engine, sessions, tables, migrations |
| [redis.md](documentation/redis.md) | Cache, taskiq broker, retries, scheduler |
| [logging.md](documentation/logging.md), [monitoring.md](documentation/monitoring.md) | Logs, metrics, health, alerting |
| [development.md](documentation/development.md), [testing.md](documentation/testing.md) | Daily work and tests |
| [environment.md](documentation/environment.md), [docker.md](documentation/docker.md) | Environments, secrets, staging, container commands |
| [adr/](documentation/adr/README.md) | Architecture decision records |

## Roadmap

This Roadmap, [Known issues](#known-issues) and [Open decisions](#open-decisions) are the whole backlog. The findings of the November 2026 security and quality review that are still open are listed here; the review documents themselves are in the git history (the review plan as of commit `0b20a46`). Phases are ordered by risk reduction per effort. Acceptance criteria are in italics.

### Phase 0: Repository and tooling hygiene

- [x] Strict ruff rule set (`E,W,F,I,B,UP,S,ASYNC,N,D,ANN,RUF,PL,PT,SIM,T20,ERA,TRY,FAST,C4,DTZ,EM,LOG,G,PTH,RET,ARG,TC,BLE,FBT,A,ISC,PIE,PERF,FURB,SLF,TID,ICN,INP,PGH`) with `target-version = "py314"` and reasoned ignores in `[tool.ruff]` in `pyproject.toml`. `uv run ruff check` finds nothing.
- [x] `mypy --strict` for `src` and `tests`. `pyright` strict is the second type gate; `ty` is informational only ([ADR 0011](documentation/adr/0011-type-checking-mypy-and-pyright-strict.md)).
- [x] Test and lint tools live in the PEP 735 groups `test` and `lint`; `dev` includes both. *The production image contains no test tooling.*
- [x] Packaging: `uv_build` with a `src` layout; `[project].version` is the only version source (`APP_VERSION`).
- [x] `.python-version` (3.14), `requires-python = ">=3.14"`, `python:3.14-slim` base image.
- [ ] `.env.example`. Partly done: `.env` is kept as the tracked template and `.gitignore` covers `htmlcov/`, `.coverage` and `*.egg-info/`.
- [x] `compose.dev.yaml` with Postgres 18 and Redis 7 for local development.
- [ ] A task runner (`justfile` or `Makefile`): `install`, `dev`, `test`, `lint`, `typecheck`, `migrate`, `build`.
- [ ] `pre-commit` (or `prek`) with ruff, mypy, gitleaks and `uv lock --check`.
- [x] The empty template module is gone; modules follow the fixed layout and [modules.md](documentation/modules.md) shows a complete example.
- [x] Repair the local virtualenv (`uv sync --reinstall`); documented in [Commands](#commands).

### Phase 1: Security hardening

- [x] Startup guard: refuse to boot outside `dev`/`unittest` with a default or weak `JWT_SECRET_KEY`, with (admin panel enabled) a default or weak `ADMIN_PASSWORD`/`ADMIN_SECRET_KEY`, and with a default or non-https `FRONTEND_URL`. Partly: `DATABASE_URL` defaults are not checked.
- [x] JWT claims `iss` and `aud` from `JWT_ISSUER` and `JWT_AUDIENCE` (guarded outside `dev`/`unittest`), required and compared exactly; the `typ` header `at+jwt` (RFC 9068) replaces the `type` claim; algorithm pinned; `exp`/`iat`/`nbf`/`sub`/`jti`/`sid` required, `sub` and `sid` UUIDs; no `username` claim (no personal data in the token).
- [x] Refresh cookie: `__Secure-refresh_token` with `Secure` outside `dev`/`unittest` (`__Host-` requires `Path=/` and would widen the cookie's path), `HttpOnly`, `SameSite=Strict`, `Max-Age` = the remaining life of its token; the deletion carries the same name and attributes. Dev and the tests keep `refresh_token` without `Secure` (browsers refuse `__Secure-` cookies on `http://localhost`).
- [x] A short reuse interval for the previous refresh token (frontend [task 5](../frontend/documentation/backend-contract.md#backend-task-5-a-short-reuse-interval-for-the-previous-refresh-token), [ADR 0015](documentation/adr/0015-refresh-token-reuse-interval.md)): once, within `REFRESH_TOKEN_REUSE_INTERVAL_SECONDS` (15), while its successor is unused; audited.
- [x] Forced password change as a restricted session (known issue 16, [ADR 0016](documentation/adr/0016-forced-password-change-as-restricted-session.md)): login says `password_change_required`; until the password changes, `CurrentUser` (and `by_user`) answers 403 `password_change_required` except on the profile, the password change, refresh and the logouts. Every change and reset refuses the current password (400 `password_unchanged`); a reset for an inactive or admin-locked account is refused like a closed link.
- [x] Revoke all sessions on password reset and password change, in the transaction that writes the new hash; a login or a second change racing it gets nothing, and access tokens issued before it get 401 (`users.password_changed_at`, [authentication.md](documentation/authentication.md#tokens)); `POST /auth/logout-all`. (Password change keeps the caller's session.)
- [x] Email-change flow: `PUT /users/me/email` creates a pending change, `POST /auth/email/verify` consumes the `CHANGE_EMAIL` token, dedicated template, `EMAIL_CHANGED` audit event; confirming invalidates open password-reset tokens.
- [x] Rate limiting in the app on Redis (D4, [ADR 0013](documentation/adr/0013-rate-limiting-in-the-app-on-redis.md)): per address on the auth routes, per address and username on login, per email address on forgot-password, per IPv6 /48 on login and forgot-password, per user and per recipient address on the credential changes and the verification resend, per session family on refresh (live tokens only; a rotated token always reaches reuse detection), per address on the admin login; 429 `rate_limited` with `Retry-After`, counted before any lookup or Argon2. The account lock and the admission limiter stay behind it. The coarse per-address limit at the proxy is the deploy round.
- [x] Uniform credential error (`invalid_credentials`) for locked, inactive and unknown accounts; the real reason is logged and audited server-side only.
- [ ] Security headers: HSTS (behind TLS) and `Content-Security-Policy: frame-ancestors 'none'`. Done: `X-Content-Type-Options`, `X-Frame-Options`, `Referrer-Policy`, `Permissions-Policy` on every response and `Cache-Control: no-store` under `API_PREFIX`; HSTS belongs to the TLS proxy.
- [x] Trusted proxies: `run.py` passes `FORWARDED_ALLOW_IPS` to uvicorn; access and audit logs read the client IP from the ASGI scope.
- [ ] CORS methods and headers from `Settings`. Partly done: origins come from `CORS_ORIGINS` (`*` refused); methods and headers are still `*`.
- [ ] Admin panel: Argon2 hash for the admin password, `token_hash` hidden in the sessions detail view. Done: `ADMIN_ENABLED` (on by default only in `dev`), constant-time compare of the credentials, read-only views, audited actions, CSRF protection.
- [ ] Protect `/metrics` (network policy or bearer token). Done: the `active_refresh_tokens` gauge and its `KEYS` scan are removed.
- [ ] Request limits. Done: `MAX_REQUEST_BODY_BYTES` (413, in the request middleware), `strict_content_type` kept on. Open: a per-request timeout (proxy, deploy round).
- [x] Pydantic request models with `extra="forbid"`; separate create, update and response schemas (OWASP API3).
- [ ] Login CSRF: `POST /auth/*` has no `Origin` or `Sec-Fetch-Site` check (the Fetch Metadata guard in `src/app/core/admin.py` covers the admin panel only). The login takes a form-encoded body, which a cross-site form can send without a CORS preflight, and the refresh cookie is `SameSite=Strict`. Decide on a check for the cookie-setting routes; the impact has not been tested in a browser.
- [ ] `SECURITY.md` with disclosure process and supported versions.
- [ ] Email links to the frontend routes (frontend [task 2](../frontend/documentation/backend-contract.md#backend-task-2-email-links-to-the-frontend-routes)). Done: absolute URLs from `FRONTEND_URL` to the two paths from the settings, URL-encoded token. Open: `/en/user/…` once the user's locale is stored, and `/user/einladung?token=` with the invitation flow (task 1).
- [ ] `POST /auth/password/forgot` (frontend [task 3](../frontend/documentation/backend-contract.md#backend-task-3-distinct-error-codes-and-a-consistent-forgot-password-answer)). Done: the answer is always 202, also when enqueueing fails and for an inactive or admin-locked account. Open: equal response times for known and unknown addresses (known issue 23, mitigated by the rate limits).

### Phase 2: API contract

- [x] API versioning: all module routers are mounted under `API_PREFIX` (`/api/v1`); `/`, `/health`, `/health/ready` and `/metrics` stay unversioned. Old paths return 404.
- [ ] Align the Swarm stack's Traefik router with `/api/v1`: `api-prod-strip` still strips `/api`, which would hand the app `/v1/...` (frontend [task 4](../frontend/documentation/backend-contract.md#backend-task-4-refresh-cookie-path-behind-the-api-prefix); deploy round).
- [x] Error format decided (D1, [ADR 0002](documentation/adr/0002-rfc9457-errors-plain-responses-api-v1.md)); one handler set in `src/app/core/errors.py`: validation, auth, named domain errors, unhandled 500 without internals, rendered by the request middleware with `X-Request-ID`, `request_id` and the security and CORS headers.
- [x] Named exceptions in services instead of `(None, "message")` tuples; routers do not catch `Exception`.
- [x] `response_model` (or a return annotation) on every module route; FastAPI serialises Pydantic directly.
- [x] Pagination helper: `Pagination`, `paginate` and `Page` in `app.core` ([ADR 0017](documentation/adr/0017-cursor-pagination.md)): keyset pages newest first along a UUIDv7 key, opaque cursor, `limit` default 20, max 100; a bad cursor is a 422 at `query.cursor`. No built-in route lists anything yet.
- [x] Optional `Idempotency-Key` (D9, [ADR 0014](documentation/adr/0014-idempotency-keys-in-postgres-same-transaction.md)): the `Idempotent` marker for module routes, key rows in PostgreSQL in the request's own transaction, 400/409/422 per draft-ietf-httpapi-idempotency-key-header-09, replay with `Idempotent-Replayed: true`, 24 h retention with an hourly cleanup; on register, forgot and reset password, verify and resend, and the profile, password and email changes (the profile update got a limit of 30 per minute per user: every marked route has a rate limit before the marker). Forgot password commits at the same point for every address, so a parallel same-key pair does not tell known from unknown addresses.
- [ ] `ETag`/`If-Match` on mutable resources (412 on mismatch).
- [ ] Health endpoints: Done: `GET /health` (liveness) and `GET /health/ready` (503 on a failed check); the `HEALTHCHECK` uses `/health`. Open: 503 during shutdown, `GET /health/startup`, the Swarm probes.
- [ ] OpenAPI: `summary`, `description` and `responses` per route (done, guarded by `tests/unit/core/test_openapi_contract.py` and the snapshot); still open: response examples, the CI export, a lint (Spectral or vacuum) and a diff against the previous release (oasdiff).
- [x] Timezone-aware timestamps everywhere (`utcnow()`, ruff `DTZ`), RFC 3339 output.
- [ ] Invitation endpoints `POST /auth/invitations/lookup` and `POST /auth/invitations/accept` (frontend [task 1](../frontend/documentation/backend-contract.md#backend-task-1-invitation-endpoints-new)): tokens only in request bodies, stored as SHA-256 hashes, single use and expiring; the email is bound to the invitation; the accepted user is created verified and joined to the workspace in one transaction; rate limiting, no enumeration, audit events.
- [x] Distinct error codes for the token endpoints: `token_invalid`, `token_expired`, `token_used` replace `invalid_token` on `POST /auth/password/reset` and `POST /auth/email/verify` (frontend [task 3](../frontend/documentation/backend-contract.md#backend-task-3-distinct-error-codes-and-a-consistent-forgot-password-answer)); every reason other than the token's own redemption or expiry is `token_invalid`, so the code tells nothing about the account. `email_already_verified` ships on the resend.

### Phase 3: Reliability and observability

- [x] Pure ASGI middleware instead of `BaseHTTPMiddleware`: one `RequestMiddleware` ([ADR 0005](documentation/adr/0005-single-asgi-request-middleware.md)).
- [ ] Tracing: FastAPI native OpenTelemetry (`FastAPI(telemetry=...)`, 0.142+; currently switched off in `create_app()`) plus SQLAlchemy, psycopg, redis and httpx instrumentation; OTLP to Alloy and Tempo; W3C `traceparent`; `trace_id` and `span_id` in log records.
- [ ] Logs: hash or drop client IPs per policy (IPs are still logged); `opentelemetry-instrumentation-logging`. Done: no emails, usernames or query strings in `http.access`.
- [ ] Metrics: align with OTel HTTP semantic conventions (`http.server.request.duration`, `http.route`); add cache hit/miss, task queue depth and DB pool usage.
- [ ] Graceful shutdown: `--timeout-graceful-shutdown`, readiness flips to 503 on SIGTERM, Swarm `stop_grace_period`. The review doubted the 503 flip is possible, because uvicorn closes its listener before the lifespan shutdown runs; this has not been verified.
- [x] Settings as an explicit dependency (`get_settings()` cached, `SettingsDep`); importing a module reads no settings and opens no connection.
- [x] `fastapi run` / `fastapi dev` through `[tool.fastapi] entrypoint`; `run.py` is the launcher.
- [ ] Alerting rules in Prometheus (error rate, p95 latency, pool exhaustion, brute force) and a provisioned API dashboard.

### Phase 4: Data layer

- [x] Unit of work: crud functions never commit; the service commits once per use case and documents every intended second commit. Registration is atomic. A unit test checks every module's `crud.py` ([database.md → Transactions](documentation/database.md#transactions)).
- [x] Base model mixins in the core: `UUIDPrimaryKey`, `CreatedAt`, `Timestamps` (server defaults). No `version` column and no soft delete until a module needs them (owner decision 2026-11-22).
- [x] UUIDv7 primary keys, generated in Python (D10, [ADR 0012](documentation/adr/0012-schema-conventions-uuidv7-value-enums-usernames.md)).
- [x] Enums as VARCHAR with a CHECK constraint on the values (`value_enum`); usernames unique regardless of case.
- [x] Absolute session (family) lifetime, `SESSION_MAX_LIFETIME_DAYS`.
- [x] Session cleanup job: `auth.cleanup` at 03:00 UTC deletes ended sessions and closed email tokens after `AUTH_CLEANUP_RETENTION_DAYS`, in batches.
- [x] SQLAlchemy naming convention for constraints; one reviewed baseline revision; a test runs the migrations up, down and up and `alembic check`.
- [ ] `alembic check` in CI (D5); migration review checklist (expand/contract, `CONCURRENTLY`).
- [x] SQLAlchemy 2.1 (`sqlalchemy[asyncio]`, psycopg 3).

### Phase 5: Supply chain and CI/CD

- [ ] CI pipeline (platform to be decided, D5): `uv lock --check`, ruff, mypy, pyright, pytest with the coverage gate, `uv audit`, gitleaks, semgrep, Docker build, Trivy and Grype, SBOM (CycloneDX) attached to the image, SLSA provenance.
- [ ] Dependabot or Renovate for `uv.lock`, Docker base images and CI actions (pin actions by SHA).
- [ ] Conventional Commits enforced; automated changelog and semantic version tags.
- [ ] Mutation testing (mutmut) on `auth/service/` nightly; Schemathesis against the OpenAPI schema.

### Phase 6: Deployment hardening

- [ ] Dockerfile: `COPY --from=ghcr.io/astral-sh/uv:<pinned>`, cache mounts, `UV_COMPILE_BYTECODE=1`, digest-pinned `python:3.14-slim`, `tini` or exec-form start, read-only root file system with `tmpfs`, healthcheck without external dependencies. The image uses `psycopg[binary]` (`pyproject.toml`); the psycopg docs call the locally built `psycopg[c]` "the preferred way" for a production site (checked 2026-12-09), which needs build tools in the builder stage.
- [ ] Rate-limit infrastructure (security review 2026-11-23): a separate Redis instance for the rate-limit counters, so neither eviction nor a full cache resets them (the broker's Redis stays `noeviction`); alerts on Redis `used_memory` and on `rate_limit_fail_open_total`; Traefik's `ipStrategy.ipv6Subnet` for its own per-address limit; a pinned Redis image (the stack uses the unpinned `redis:7-alpine`; according to the review the May 2026 server CVEs are fixed in 7.4.9, and `compose.dev.yaml` pins 7.4.12).
- [ ] Swarm stack: Docker secrets for all credentials, `migrate` with a restart policy that retries a failed run a few times (`condition: on-failure` with a `max_attempts`; a migration gives up after a 5 s lock wait, and each revision commits on its own, so a retry continues where it stopped), Traefik with TLS, HTTP to HTTPS redirect, rate-limit middleware, no public `/docs`, `/openapi.json`, `/metrics`, `/admin`, `/health/ready`; resource limits reviewed; `stop_grace_period`; Postgres 18.
- [ ] Swarm stack, credentials and images (checked in `deployment/docker/api/docker-compose.yml` on 2026-12-09): `DB_PASSWORD:-postgres` and `REDIS_PASSWORD:-redispw` have public fallbacks, so use `:?` as for `JWT_SECRET_KEY`; `Settings` reads no `secrets_dir` or `*_FILE` values, so Docker secrets need a loader first; with `ADMIN_ENABLED=true` the stack needs `ADMIN_*` with `:?`; the `api` service still sets `DEBUG` and `REDIS_URL`, which `Settings` no longer has (`extra="ignore"` hides them); `api:latest` and the `taskiq-dashboard:latest` image are unpinned. Decide whether `deployment/` is tracked in git: it is ignored, so none of these fixes is versioned.
- [ ] Swarm stack, routing and network: Traefik is v2.11 with `/var/run/docker.sock` mounted read-only, so move to Traefik v3 behind a Docker socket proxy; the routers use the plain-HTTP entrypoint `web`; the `/taskiq` dashboard is routed publicly; the worker's metrics port 9000 is published; the `internal` overlay is neither `internal: true` (decide: it blocks outbound SMTP) nor `encrypted`; GZip and HSTS belong in Traefik middlewares; `/metrics` and `/health/ready` must not be public (known issue 19).
- [ ] Monitoring stack: pinned image tags, Grafana admin password from a secret, cAdvisor without `privileged` where possible, Prometheus scraping Swarm service DNS instead of `host.docker.internal`; the `api` job's `metrics_path: '/metrics/'` in `prometheus.yml` must become `/metrics` (the app serves the exact path).
- [ ] Kubernetes manifests or a Helm chart as an optional second target (probes, PDB, HPA).

### Phase 7: Documentation and compliance

- [x] `documentation/*.md` match the code (2026-11 cleanup, step S3).
- [ ] `CHANGELOG.md`, `CODEOWNERS`, `CONTRIBUTING.md`, `LICENSE` (D8).
- [ ] Compliance appendix: EU Cyber Resilience Act (SBOM, vulnerability handling, 24 h and 72 h reporting duties active since 2026-09-11), NIS2 supply-chain clauses, ISO 27001:2022 controls A.8.15, 8.16, 8.25, 8.28, 8.29, GDPR log retention policy.
- [ ] Audit log retention and personal data: `auth.cleanup` never touches `auth_audit_log`, whose rows hold the client IP address and the user agent and are kept without end; there is no account deletion flow. Decide the retention (the review proposed 365 days, configurable) and whether to store client IPs in full or truncated, then add the cleanup and the erasure path (see known issue 37 for the idempotency rows).
- [ ] Record of processing activities (GDPR Art. 30): list `idempotency_keys` as a processing of personal data (stored `UserResponse` bodies of registrations and profile changes, user ids as scope; retention `IDEMPOTENCY_RETENTION_HOURS`, 24 h, deleted within the next hour) and state there how long database backups keep these rows ([database.md](documentation/database.md#schema-idempotency_keys-core)).
- [ ] Load test baseline (k6) and documented SLOs.

## Known issues

The numbers are stable: other documents and ADRs refer to them. Closed issues stay in the list. The Roadmap phase or round of each open issue is in brackets.

**Closed**

- ~~1~~ The test harness uses the Redis Testcontainer.
- ~~2~~ The test schema comes from Alembic only (no `create_all`), and fixtures and assertions use one sync psycopg engine, so no `asyncio.run` shares the application's engine (`tests/integration/conftest.py`).
- ~~3~~ `/metrics` no longer scans Redis; the `active_refresh_tokens` gauge is removed.
- ~~4~~ `/metrics` is served at the exact path and never counted as a request.
- ~~5~~ Password reset and password change revoke sessions.
- ~~6~~ The email-change token is consumed by `POST /auth/email/verify`; `PUT /users/me/email` starts a pending change, and a dedicated template goes to the new address.
- ~~7~~ The password-reset email link is absolute (`FRONTEND_URL` + `FRONTEND_RESET_PASSWORD_PATH`), and every token link URL-encodes the token.
- ~~8~~ The refresh cookie is `__Secure-refresh_token` with `Secure` outside `dev`/`unittest`, `SameSite=Strict` and a `Max-Age`; the deletion sends the same name and attributes.
- ~~9~~ The coverage threshold exists once: `fail_under` in `[tool.coverage.report]`. `addopts` sets no `--cov-fail-under`.
- ~~10~~ No unused settings remain, and the `MAIL_*` values are `Settings` fields (`config.py`). `REDIS_URL`, `BCRYPT_ROUNDS`, `CACHE_KEY_PREFIX`, `ROUTE_CACHE_*`, `DEBUG` and `OTLP_*` are gone.
- ~~11~~ `alembic/env.py` never overrides an injected `DATABASE_URL`. With `ENVIRONMENT=dev` it fills a missing one from `.env.local`; the owner kept that convenience (2026-11-22). The log line `Using DATABASE_URL … (from environment|.env.local)` names the source, so a shell with a global `ENVIRONMENT=dev` cannot silently migrate the wrong database.
- ~~12~~ The `Dockerfile` healthcheck targets `/health`, which works with `METRICS_ENABLED=false`.
- ~~13~~ `ruff format --check` passes.
- ~~14~~ Not reproducible: the virtualenv runs Python 3.14.
- ~~15~~ Admin CSRF: sqladmin runs custom actions as `GET` requests. The admin session cookie is `SameSite=Strict`, `HttpOnly`, `Secure` outside `dev`/`unittest`, and expires 8 hours after login. A fail-safe Fetch Metadata guard answers 403 to every state-changing admin request that does not carry `Sec-Fetch-Site: same-origin`, a missing header included ([OWASP CSRF cheat sheet](https://cheatsheetseries.owasp.org/cheatsheets/Cross-Site_Request_Forgery_Prevention_Cheat_Sheet.html)). Browsers without the header (before the March 2023 baseline) cannot log in to the admin or run actions.
- ~~16~~ "Force password change" is enforced: `users.password_change_required` makes the account a restricted session (403 `password_change_required` on every `CurrentUser` route except the profile, the password change and the logouts) until a password change or reset clears it ([ADR 0016](documentation/adr/0016-forced-password-change-as-restricted-session.md)).
- ~~26~~ Reuse detection no longer ends before the session family does. A login's family has an absolute end, `SESSION_MAX_LIFETIME_DAYS` (90) after the login; no rotated session expires after it, and the cleanup deletes a family's sessions only `AUTH_CLEANUP_RETENTION_DAYS` after that end. A replayed rotated token is therefore either found (the family is revoked) or belongs to a family that has ended, whose tokens are all refused ([authentication.md](documentation/authentication.md#emails), Cleanup).
- ~~28~~ The `.env` template is a startable dev configuration: every active line holds the `Settings` default, and settings that are unset by default, secrets, `ENVIRONMENT` and `APP_VERSION` are commented out instead of empty or fixed. `tests/unit/core/test_env_template.py` copies it to `.env.local`, builds the app with `ENVIRONMENT=dev` and checks that no setting differs from its default. The Quick start copies it again.
- ~~29~~ The core tests derive the expected tables and task names from `MODULES` (`Module.models`, `Module.tasks`) and check that no table or task exists outside a registered module; the tests of `users` and `auth` name their own tables and tasks. Adding a module changes only the OpenAPI snapshot, an intended contract change ([modules.md](documentation/modules.md#step-13-regenerate-the-openapi-snapshot)).
- ~~33~~ Cross-origin browser apps can read `Retry-After` and `X-Request-ID`: `CORSMiddleware` lists both in `Access-Control-Expose-Headers` (owner decision 2026-11-23).

**Open**

17. **Mitigated:** a locked account can be told apart by response time while the Argon2 queue is loaded: a refusal on a locked account waits like an average verify, but does not queue behind other password evaluations. Since the rate limits ([ADR 0013](documentation/adr/0013-rate-limiting-in-the-app-on-redis.md)) one address gets at most 10 samples per username per 15 minutes and 20 logins a minute, so a measurement needs many addresses. It stays open because distributed clients, and every client while Redis is unreachable (fail-open), are not bounded. [Phase 3]
18. **Accepted risk:** `PUT /users/me/email` answers 409 `email_taken` when the new address belongs to another account, so a signed-in user who knows their password can test whether an address is registered. The owner accepted this: `POST /auth/register` reveals the same with its 409, and only the account holder (after the password check) can ask.
19. `/health/ready` is routed publicly by the Swarm stack; it should be reachable only from the orchestrator and monitoring. [deploy round]
20. On a Linux host shared by several users, the worker's default `PROMETHEUS_MULTIPROC_DIR` (`/tmp/taskiq-metrics`) is a predictable path in the shared `/tmp`: another local user can create it first, plant symlinks or alter the metric files. Containers, Windows and macOS (per-user temp directories) are not affected. The deploy round sets an explicit directory on a tmpfs. [deploy round]
21. **Accepted for now:** there is no dead-letter queue and no delivery cap. A message whose worker dies on every attempt (for example a crash after the mail was sent but before the acknowledgement) is redelivered every 10 minutes without end.
22. **Accepted for now:** when the scheduler fails to send a due retry (a short Redis outage during the send), taskiq's scheduler does not try that retry again until the scheduler restarts.
23. `POST /auth/password/forgot` answers an unknown address after an empty commit, a known inactive or admin-locked account after an audit row, and a known active account after a token, an audit row and the enqueue: three timing classes, so the response time tells whether an address is registered and roughly in which state. The answer itself is always 202. **Mitigated** by the rate limits: 3 requests per hour per email address, from any client, and 5 per 15 minutes per client address, counted before the lookup, so one address can be measured three times an hour; enumerating many addresses still works from many clients. Not mitigated: while Redis is unreachable, the login request that sets a timed lock (the fifth wrong password) waits up to the broker's socket timeout (5 s) for the lock notice's enqueue, which shows that the account exists; the rate limits are off in that state too (fail-open). With an `Idempotency-Key`, every path commits at the same point, so a parallel request with the same key gets 409 `idempotency_key_in_use` for every address and does not add a fourth signal (`tests/integration/modules/auth/test_idempotent_routes.py`). Equal timing is not attempted. [review plan Phase 4]
24. Retry schedules (`taskiq_retry:*`) never expire: while the scheduler is down they pile up, and the scheduler sends every overdue one when it starts again. For the token mails this is harmless (the schedule holds only the token's id, and a run after the link's expiry sends nothing), and the lock notice checks that the lock is still active; a late email-change notice is still true when it arrives. A future task with time-sensitive effects must check its own deadline. [Phase 3]
25. **Accepted:** a refresh that fails with 401 clears the refresh cookie (same name and path). If that 401 reaches the browser after the response of a login made in parallel, it deletes the new login's cookie, and the user has to sign in again. This affects availability only.
27. **Accepted:** the lock-notice throttle is check, send, record, and not atomic. After a worker backlog several lock notices of one user can go out together, at most one per lock.
30. The Swarm stack sets no `FRONTEND_URL`, `CORS_ORIGINS` or `FORWARDED_ALLOW_IPS`. With `ENVIRONMENT=prod` the startup guard stops the API until `FRONTEND_URL` is a real `https` URL, and the cookie, CORS and client-IP behaviour need the real values. Without `FORWARDED_ALLOW_IPS` every client has the proxy's address, so each per-address rate limit counts all clients together. [deploy round]
31. **Accepted (owner decision 2026-11-23):** the rate limits fail open. Every Redis error lets the request through: connection refused or reset, a connect, socket or pool-wait timeout, and error replies such as `READONLY` or `WRONGTYPE` (cashews raises each as `CacheBackendInteractionError`). A check without a configured store (code that runs outside the API lifespan, cashews' `NotConfiguredError`) and any other error answer 500. The first request after an error waits for it, about 1 s (connect, command and pool waits are each bounded to 1 s); then every check of that process skips Redis for 5 s and passes at once, so the limits stay off for up to 5 s after Redis is back. `rate_limit_fail_open_total` counts every request let through, and `rate_limit.fail_open` is logged at most once a minute per process. A refusal whose `Retry-After` cannot be read is still a 429, with the whole window as `Retry-After`. Filling Redis is a way to weaken the limits: with an evicting policy (`allkeys-lru`, which the Swarm stack's Redis uses) the logs are evicted silently and counting starts again, without any fail-open signal; with `noeviction` a full Redis keeps counting (Redis lets a script write past `maxmemory` once it has written, checked on Redis 7.4.12), but the cache and the broker on the same instance fail. A separate Redis for the counters and memory alerts are deploy-round items (Roadmap Phase 6). The account lock and the admission limiter still apply.
32. **Accepted (owner decision 2026-11-23):** a limit keyed by something others know can be used up by them. Because a refused request is recorded too (the n + 1 marker), about 4 forgot-password requests an hour keep one email address refused, for its owner as well. Each accepted request still mails the owner a fresh, valid reset link, so the owner can reset from the inbox. A 429 tells the requester that someone asked for a reset of that address within the last hour: activity, not whether an account exists (the limit counts unknown addresses the same way). The same holds for the per-recipient limits of the email change and the verification resend. NAT sharing affects the per-address limits: clients behind one address share them; the login's per-username limit is per address and username, so another address is not affected.
34. **Accepted (owner decision 2026-11-23):** parallel bursts can pass a rate limit by a few requests when they arrive at several API processes. The sliding-window log (cashews `slice_incr`) takes each hit's timestamp in the API process, and a hit counts only log entries up to its own timestamp; hits that reach Redis in another order than their timestamps miss each other's entries. Within one process the hits of a key are serialised, so a burst gets exactly the limit (`tests/integration/core/test_rate_limiting.py::TestParallel`; without the serialisation 3 to 7 of 10 parallel requests passed a limit of 2). Across processes the window is clock skew plus network jitter, so a burst that crosses the limit can pass it by about one request per other process. Exact counting needs the Redis server's clock inside the script (a short own Lua script, which leaves cashews' primitives) or cashews' fixed-window `incr` (exact under concurrency, but up to twice the limit at a window edge). Neither is worth it: a few extra attempts change nothing, the per-account lock stays exact, and cashews stays the basis. [D4 follow-up]
35. **Accepted (owner decision 2026-11-23):** a request with an `Idempotency-Key` that commits early (a password confirmation, for example) and then runs longer than 60 s before its response is stored is answered 409 `idempotency_outcome_unknown` to a retry, although it may still finish. No built-in route runs that long; there is no app-level request timeout yet (Roadmap Phase 1, request limits). [D9]
36. A route that serves signed-in and anonymous callers alike (`OptionalUser`) scopes an idempotency key by user when the request carries a valid access token and by route when it does not. A retry whose token expired in between therefore runs again. No built-in route is affected: the marked routes either require a token or are called without one. [D9]
37. Stored idempotent responses can hold personal data (the `UserResponse` of a registration or a profile change) and are deleted only by the hourly `maintenance.idempotency_cleanup`; while no scheduler runs, they stay longer than `IDEMPOTENCY_RETENTION_HOURS`, like the sessions and email tokens of `auth.cleanup`. An account deletion flow (not built yet) must delete the user's rows (`scope = 'user:<id>'`). [D9, Phase 7]
38. A login holds one pooled database connection while it waits for the admission limiter (`PASSWORD_HASH_CONCURRENCY`) and during the Argon2 verify: the username lookup starts the transaction, and `authenticate_user` commits only after a failure or a cleared lock. A burst of logins from many addresses can therefore use up the pool (`DB_POOL_SIZE` + `DB_MAX_OVERFLOW`, per process) and make other requests wait for `DB_POOL_TIMEOUT`. The rate limits and the admission limiter bound the burst, but do not remove the cause. [Phase 4]
39. `PATCH /users/me` cannot clear `display_name`: an omitted field and an explicit `null` both keep the current value (`update_profile` ignores `None`). Telling them apart needs `model_fields_set` and is a contract change. [Phase 2]
40. **Accepted for now:** `UserResponse` carries placeholder values (`roles=["test"]`, `permissions=["posts:create", "posts:read"]`, a fixed `preferences` object and an empty `profile_picture_url`), and the three `/auth/2fa/*` routes answer 501. They stay until the authorisation model is decided (D3); do not build on them.
41. **Accepted in the 2026-11 cleanup:** the admin user list keeps sqladmin's export on, which writes the list columns (username, email address, display name) of every user. Only a signed-in admin can use it. [D2]
42. An email address with non-ASCII characters in the local part or the domain passes validation (`EmailStr` uses `email-validator` with SMTPUTF8 allowed, checked with pydantic on 2026-12-09). Whether the SMTP server and `fastapi-mail` deliver to such an address is untested. [Phase 1]

## Open decisions

Decisions deliberately deferred. A decision that is taken gets an ADR, and its row then links to it. Do not resolve one silently in code.

| # | Topic | Options | Current lean |
|---|---|---|---|
| D1 | Error response format | keep the `success/data/error/metadata` envelope, or RFC 9457 `application/problem+json` | **Decided 2026-11-16:** RFC 9457 for errors, plain typed responses for success, API under `/api/v1`. See [ADR 0002](documentation/adr/0002-rfc9457-errors-plain-responses-api-v1.md) (implemented) |
| D2 | Admin panel | keep `sqladmin` and harden it, or remove it from the boilerplate | keep, off by default outside `dev`; the review added: never route it publicly, give admins their own accounts through RBAC (D3) instead of one shared login, and remove the panel if that is too much work |
| D3 | Authorization model | generic RBAC/permissions tables in the boilerplate, or leave `roles`/`permissions` placeholders | add RBAC as its own phase; the review sketched four tables, a `require_permissions` dependency that denies by default, and no permissions in the JWT without a permission version |
| D4 | Rate limiting placement | in-app (`limits` + Redis) plus Traefik, or gateway only | **Decided 2026-11-23:** in the app, a core helper on cashews' Redis primitives (no `limits`), fail-open, keys as HMACs; Traefik's coarse per-address limit in the deploy round. See [ADR 0013](documentation/adr/0013-rate-limiting-in-the-app-on-redis.md) (implemented) |
| D5 | CI platform | GitHub Actions, GitLab CI, other | undecided |
| D6 | Type checker | mypy strict as the gate with `ty` advisory, or pyright | **Decided 2026-11-22:** mypy strict and pyright strict are both gates, `ty` is informational. See [ADR 0011](documentation/adr/0011-type-checking-mypy-and-pyright-strict.md) |
| D7 | Repository layout | monorepo README at the root plus this file, one AGENTS.md per package | root overview and per-package files (in place) |
| D8 | License and compliance scope | internal, or open source; whether CRA/NIS2 deliverables (SBOM, SECURITY.md, reporting process) are mandatory | treat as mandatory for an industrial product |
| D9 | Idempotency keys | implement in the boilerplate now (the frontend blueprint requires them) or later | **Decided 2026-11-23:** now, opt-in per route with `Idempotent`; key rows in PostgreSQL in the transaction of the business write, no Redis lock; 422 on a payload mismatch, 409 while running. See [ADR 0014](documentation/adr/0014-idempotency-keys-in-postgres-same-transaction.md) (implemented) |
| D10 | Primary key strategy | UUIDv4, UUIDv7, bigint | **Decided 2026-11-22:** UUIDv7 generated in Python (`uuid.uuid7()`), a module may opt out to UUIDv4 per table. See [ADR 0012](documentation/adr/0012-schema-conventions-uuidv7-value-enums-usernames.md) (implemented) |
| D11 | Deployment target | Docker Swarm (current), Kubernetes, both | Swarm now, Kubernetes manifests later |
| D12 | Password hashing library | keep `argon2-cffi` directly, or `pwdlib` (FastAPI tutorial default, bcrypt upgrade path) | keep `argon2-cffi` |

## Standards and references

- OWASP API Security Top 10 (2023), OWASP ASVS 5.0, OWASP Cheat Sheets: REST Security, Password Storage, JWT
- RFC 8725 (JWT Best Current Practices), RFC 9457 (Problem Details), RFC 9562 (UUIDv7), RFC 9745 (Deprecation header), RFC 8594 (Sunset header)
- OpenTelemetry HTTP semantic conventions; W3C Trace Context
- The Twelve-Factor App and the "Beyond the Twelve-Factor App" additions (API first, telemetry, auth)
- FastAPI docs: Bigger Applications, Dependencies with yield, OpenTelemetry, Deployment with Docker
- Docker build best practices; uv Docker integration guide; SLSA v1.2; CycloneDX 1.7
- EU Cyber Resilience Act (Regulation (EU) 2024/2847); NIS2 (NIS2UmsuCG in Germany); ISO/IEC 27001:2022
