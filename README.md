# API Backend Boilerplate

A module boilerplate for REST APIs on **FastAPI**, **PostgreSQL**, **Redis** and **Python 3.14**. A stable **core** ships user accounts, authentication and sessions, background jobs, caching, structured logging, metrics and a Docker Swarm deployment. It contains **no business features**: you build an app by adding modules and you do not edit the core.

> **Status (2026-12-10):** the 2026-11 cleanup and the B2 contract work (refresh cookie, token claims, reuse interval, forced password change, rate limits, idempotency keys, pagination) are done, and so is a readability refactor of the core and the built-in modules. M0 of the roadmap (foundation) is in progress. The plan from here (the default module set, the admin control plane, the single-server deployment) is in the [Roadmap](documentation/roadmap.md).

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
11. [Roadmap](#roadmap) (moved to [documentation/roadmap.md](documentation/roadmap.md))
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
| Auth | Built-in `auth` module: register, login (OAuth2 password form, with the username or the email address; audit events and logs name the method, never the name), refresh with rotation and reuse detection (a lost refresh answer is tolerated once within 15 s), logout and logout-all, a list of the user's sessions with ending one, email verification, password reset, password and email change, a forced password change as a restricted session, account lockout, rate limits per address, account, email address, user and session, audit events ([authentication.md](documentation/authentication.md)) |
| API contract | Everything under `/api/v1`, plain typed responses, RFC 9457 `application/problem+json` errors with a stable `code` ([ADR 0002](documentation/adr/0002-rfc9457-errors-plain-responses-api-v1.md), frontend view: [backend-contract.md](../frontend/documentation/backend-contract.md)) |
| Data | PostgreSQL 18, Alembic migrations (async `env.py`, post-write ruff hooks), model mixins for UUIDv7 primary keys and `timestamptz` columns, deterministic constraint names, enums as checked VARCHAR values ([ADR 0012](documentation/adr/0012-schema-conventions-uuidv7-value-enums-usernames.md)) |
| Caching | `@cached(ttl, key)` and `invalidate(pattern)` on Redis (cashews, JSON values), `RedisDep` for direct access ([redis.md](documentation/redis.md)) |
| Request limits | `rate_limit(...)` and `hit(...)`: sliding-window rate limits on Redis with 429 and `Retry-After`, keys stored only as HMACs; a request body limit with 413 ([ADR 0013](documentation/adr/0013-rate-limiting-in-the-app-on-redis.md)) |
| Safe retries | `Idempotency-Key` on every route that creates something or has a side effect: a module marks a route with `Idempotent`; the key row commits in the request's own transaction, a retry gets the stored response ([ADR 0014](documentation/adr/0014-idempotency-keys-in-postgres-same-transaction.md), [api.md](documentation/api.md#idempotency-keys)) |
| Background jobs | taskiq 0.13 on a Redis stream with acknowledgements, delayed retries that expire, a cron scheduler, a database session per task, a timeout and a deadline per task, transactional mail tasks. The worker records every run (`job_runs`) and moves every message that failed for good, was delivered too often or came too late to a dead letter that an admin can replay ([redis.md](documentation/redis.md#job-tracking), [ADR 0035](documentation/adr/0035-job-tracking-dead-letters-and-the-jobs-module.md)) |
| Runtime config | Feature flags (per user, organization or percentage), runtime settings and a kill switch per module, changed with the CLI groups `flag` and `setting` or the admin API of the built-in `config` module (step-up and a reason on every change) without a restart; a setting's default can come from a `RUNTIME_*` variable (code < environment < admin panel); the public flags and settings are served to the frontend by `GET /api/v1/config`; every process follows within a second, every change is audited ([ADR 0029](documentation/adr/0029-runtime-flags-settings-and-kill-switches.md), [runtime-config.md](documentation/runtime-config.md)) |
| Permissions | Permissions declared by modules (`implies`, `own`, `sensitive`, default roles), fixed platform roles with time ranges, reasons and history, `require_platform_permission` on a route, checked from PostgreSQL on every request; a platform role needs a second factor. The admin routes wait for the admin session; `superadmin set` makes the first administrator ([ADR 0022](documentation/adr/0022-permissions-platform-roles-and-declared-permissions.md), [permissions.md](documentation/permissions.md)) |
| Organizations | Built-in `organizations` module under `/api/v1/orgs`: organizations, memberships, the four default roles, several roles per member with time ranges, reasons and history, the owner rules (no escalation, no change of one's own roles, a last owner stays), `require_org_permission` and `OrgMember` for a module's routes, and row-level security on the tables inside one organization (`bind_org`). Permissions are resolved from PostgreSQL once per request, with no cache. Invitations to an email address, accepted after signing in (an invitation creates no account), with a daily cleanup of old ones. Custom roles with ticked permissions, a holder limit, a history of every change, an edit preview and a transfer of a role; a startup report of stored permission names no module declares and a rename helper for migrations. Groups of members that roles are assigned to, and an endpoint that explains where a member's permission comes from ([ADR 0023](documentation/adr/0023-organizations-roles-groups-and-resource-access.md), [organizations.md](documentation/organizations.md)) |
| Observability | structlog JSON logs on stdout with request IDs, Prometheus metrics at `/metrics`, `/health`, `/health/startup` and `/health/ready` ([logging.md](documentation/logging.md), [monitoring.md](documentation/monitoring.md)) |
| Admin | sqladmin panel at `/admin`: read-only users, sessions and audit trail; every change is an audited action through the auth services; on by default only in `dev` |
| Admin jobs | Built-in `jobs` module under `/api/v1/admin/jobs`, one admin page per view: overview (queue, outbox, workers, scheduler, throughput), runs and the attempts of one message, dead letters (replay, bulk replay, discard, a badge with the open count), schedules (next runs, pause, resume, run now), manual starts of the modules' `AdminJob`s and the task catalogue with figures. `support` reads; `admin` changes, with a step-up and a reason, and every change is audited ([ADR 0035](documentation/adr/0035-job-tracking-dead-letters-and-the-jobs-module.md)) |
| Admin manifest | Built-in `admin` module: `GET /api/v1/admin/manifest` tells the admin frontend which modules are on, which sidebar entries the caller's platform permissions allow and which external tools (`TOOLS` in `src/app/modules/admin/admin.py`) it may open ([ADR 0021](documentation/adr/0021-admin-session-audience-and-step-up.md#amendment-2026-12-21-manifest)) |
| Tooling | uv, ruff (strict rule set), ty as the type gate, pytest with Testcontainers, Schemathesis, Hypothesis, pytest-alembic and mutmut, GitHub Actions, multi-stage Dockerfile |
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

`compose.dev.yaml` starts Postgres 18 and Redis 7 on `127.0.0.1:5432` and `127.0.0.1:6379`, with the public development credentials that match the defaults in `Settings`. Postgres starts with its superuser `postgres` only; step 4 creates the database roles `app_owner` (migrations), `app_rw` (the application) and `app_ro` ([database.md → Roles](documentation/database.md#roles)). Never use it outside a developer machine. If a port is taken, set `DEV_POSTGRES_PORT` or `DEV_REDIS_PORT` for the command and change `DB_PORT`, `CACHE_PORT` and the `TASKIQ_*_URL` values in `.env.local`. Stop with `docker compose -f compose.dev.yaml down`; add `-v` to delete the data.

### 3. Configure

Copy the template:

```bash
cp .env .env.local          # PowerShell: Copy-Item .env .env.local
```

`.env` is the tracked reference of every variable. Each active line holds the default from `Settings`, which matches `compose.dev.yaml`. Commented out are `ENVIRONMENT` (process environment only), `APP_VERSION` (the installed package version), the secrets and the settings that are unset by default (Redis password, mail account). An unedited copy therefore changes nothing for `run.py dev`, and the `db` commands of the CLI find the database and the three role passwords in it. `tests/unit/core/test_env_template.py` proves both.

`.env.local` is git-ignored and read only when `ENVIRONMENT=dev` (`python run.py dev`, `python -m app.cli --env dev`, or `ENVIRONMENT=dev` for Alembic). Change the values you need there. A real environment variable always wins over `.env.local`. Every other environment expects variables injected by the runtime (Docker, Swarm, CI).

### 4. Set up the database and run

```bash
uv run python -m app.cli --env dev db setup      # asks for the superuser's password: postgres
uv run python run.py dev                         # after new revisions: db migrate first
```

`db setup` connects as the superuser `postgres` (`--superuser` names another; `PGPASSWORD` skips the prompt), creates the roles `app_owner`, `app_rw` and `app_ro` with the passwords `DB_OWNER_PASSWORD`, `DB_APP_PASSWORD` and `DB_READONLY_PASSWORD`, then migrates to the head. It can run again; `db check` compares the database with what it set up ([database.md → The db commands](documentation/database.md#the-db-commands)).

**Database created before 2026-12-11?** It got its roles from the removed `dev/postgres-init` script, with the same passwords; `db setup` adopts them. Replace the old `DATABASE_URL` and `MIGRATION_DATABASE_URL` lines of your `.env.local` with the `DB_*` lines of the template. A database stamped with a revision that no longer exists ("Can't locate revision") must be deleted: `docker compose -f compose.dev.yaml down -v` (a natively installed PostgreSQL: `DROP DATABASE`), start it again and run `db setup` ([database.md → Revisions](documentation/database.md#revisions)). Do not `alembic stamp` it onto the baseline: its schema is not the baseline's.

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
| http://localhost:8000/health/startup | Startup (database schema at the migration head) |
| http://localhost:8000/health/ready | Readiness (PostgreSQL and Redis) |
| http://localhost:8000/metrics | Prometheus metrics |
| http://localhost:8000/admin | Admin panel (mounted by default only in `dev`; `admin` / `admin` by default) |

To add your own feature, follow [documentation/modules.md](documentation/modules.md).

## Project layout

```
backend/
├── run.py                     # launcher: python run.py [dev|unittest] [--host] [--port] [--reload]
├── .github/workflows/         # CI (ci.yml on every change, weekly.yml deep tests)
├── pyproject.toml             # dependencies, uv groups, ruff, ty, pytest, coverage, mutmut
├── uv.lock                    # locked dependency graph (commit it)
├── compose.dev.yaml           # local Postgres 18 and Redis 7
├── Dockerfile                 # multi-stage build, non-root runtime
├── .env                       # tracked template; copy to .env.local (git-ignored)
├── alembic.ini, alembic/      # migrations (async env.py, ruff post-write hooks)
├── src/app/
│   ├── main.py                # create_app(): middleware, routers of MODULES, lifespan
│   ├── worker.py              # taskiq worker and scheduler root (python -m app.worker)
│   ├── relay.py               # outbox relay, admin dispatches and audit sealer process (python -m app.relay)
│   ├── cli/                   # operator commands: python -m app.cli [--env ENV] db|audit|flag|setting|log-level|superadmin ...
│   │   ├── db.py              # db bootstrap|migrate|check|setup (roles, database, schema)
│   │   ├── audit.py           # audit verify
│   │   ├── flag.py            # flag list|set|clear|override
│   │   ├── setting.py         # setting list|set|reset
│   │   ├── log_level.py       # log-level list|set|clear
│   │   └── superadmin.py      # superadmin set|unset <email>
│   ├── core/                  # infrastructure; public facade in __init__.py (__all__)
│   │   ├── config.py          # Settings, get_settings, SettingsDep, startup guard
│   │   ├── database.py        # engine, session factory, DbSession, Base, utcnow, bind_org (row-level security)
│   │   ├── errors.py          # AppError family, RFC 9457 handlers, DB error details
│   │   ├── security.py        # JWT, Argon2 password hashing, token hashing, derived keys
│   │   ├── middleware.py      # request id, access log, HTTP metrics, security headers
│   │   ├── csrf.py            # SameSiteOnly: login CSRF guard of the cookie routes
│   │   ├── idempotency/       # Idempotency-Key: models, errors, guard, openapi, cleanup
│   │   ├── outbox/            # publish, relay batch, inbox, cleanup (tables outbox, inbox)
│   │   ├── audit/             # audit trail: models, record_audit, sealer, verify, retention
│   │   ├── runtime/           # flags, settings, kill switches: tables, snapshot, changes, guard
│   │   ├── log_levels/        # runtime log levels per module: Redis hash, apply and revert, changes
│   │   ├── permissions/       # platform roles: assignments table, grant and revoke, resolution, the check
│   │   ├── jobs/              # job tracking: tracking middleware, run records, dead letters, dispatches, pauses, presence, cleanup (tables job_runs, dead_letters, job_dispatches, job_pauses)
│   │   ├── control.py         # control channel: Redis pub/sub announcements, reload loop
│   │   ├── health.py          # /health, /health/startup, /health/ready, /metrics
│   │   ├── cache.py           # RedisDep, cached, invalidate
│   │   ├── rate_limiting.py   # rate_limit, hit, by_ip
│   │   ├── tasks.py           # task decorator (labels, run gate), TaskDbSession, broker, retry, scheduler source
│   │   ├── mail.py            # fastapi-mail wrapper, send_templated_email
│   │   ├── logging.py         # structlog setup, get_logger
│   │   ├── contract/          # Module v2, its declarations (permissions, flags, admin, ...) and the role sets
│   │   ├── registry.py        # build_registry: checks and collects every declaration
│   │   ├── admin.py           # sqladmin factory, CSRF guard, action helpers
│   │   └── templates/         # base.html, the email layout
│   └── modules/
│       ├── __init__.py        # MODULES: the registered modules
│       ├── users/             # the account: /users/me routes, credentials, sessions, email tokens, MFA, mails, admin views
│       ├── auth/              # the sign-in flows under /auth: register, login and its MFA step, refresh, logout, reset, verify
│       ├── permissions/       # admin API of the platform roles, catalogue, sqladmin view (reachable with roadmap M2.6)
│       ├── organizations/     # /orgs, /invitations: organizations, memberships, default roles and their assignments, invitations, OrgMember, require_org_permission
│       ├── audit/             # admin search, chain status and verification of the audit trail; sqladmin views
│       ├── config/            # admin API of runtime log levels, kill switches, flags and settings (step-up, reason)
│       ├── jobs/              # admin API of the background work: overview, runs, dead letters, schedules, manual starts, task catalogue (step-up, reason)
│       └── admin/             # GET /admin/manifest: active modules, permitted sidebar entries, external tools (admin.py: TOOLS)
├── tests/
│   ├── helpers.py             # shared test helpers
│   ├── unit/                  # no Docker: core/, modules/<name>/
│   └── integration/           # Testcontainers: core/, contract/, modules/<name>/, admin/
├── deployment/docker/         # Swarm stack, monitoring, network (git-ignored, see Deployment)
└── documentation/             # topic pages and ADRs
```

A module uses only these names, and only those it needs: `__init__.py`, a `router/` package (one file per route), `schemas.py`, `service.py`, `crud.py`, `models.py`, `dependencies.py`, `errors.py`, `tasks.py`, `admin.py` and a `templates/` folder. `service`, `crud` and `schemas` may also be packages, split by use case or table ([ADR 0018](documentation/adr/0018-service-and-crud-packages.md), [ADR 0032](documentation/adr/0032-code-follows-the-url-split.md)). A unit test enforces this. The rules are in [AGENTS.md → Module layout](AGENTS.md#module-layout).

## How it fits together

- **Core and modules.** Imports point one way: `core ← users ← auth ← permissions ← organizations ← audit ← config ← jobs ← admin ← your modules`. A module imports infrastructure from `app.core` only. `create_app()` mounts every module router under `API_PREFIX`; the worker imports each module's tasks and Alembic each module's models. Details: [general-structure.md](documentation/general-structure.md).
- **Requests.** One pure-ASGI middleware ([ADR 0005](documentation/adr/0005-single-asgi-request-middleware.md)) sets the request id and the security headers, writes the access log and records the HTTP metrics. A route calls one service function; the service owns the transaction.
- **Errors.** Services raise `AppError` subclasses. Handlers render them as RFC 9457 problem responses with a `code` and the `request_id` ([api.md](documentation/api.md)).
- **Background work.** A service writes an outbox message in its own transaction; the outbox relay sends it to taskiq after the commit, and a worker runs the subscribed task. Nothing is lost when the API crashes or the broker is down. Task arguments hold row ids only ([outbox.md](documentation/outbox.md), [redis.md](documentation/redis.md)).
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
| Background jobs | taskiq on a Redis stream with acknowledgements ([ADR 0009](documentation/adr/0009-taskiq-redis-stream-broker-and-delayed-retries.md), [0010](documentation/adr/0010-token-emails-rekeyed-in-the-worker.md), [0035](documentation/adr/0035-job-tracking-dead-letters-and-the-jobs-module.md)) | async-native, FastAPI-style dependencies, cron via labels, at-least-once delivery | Celery (no async tasks), arq (maintenance only) |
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
| `dev` | on | coloured console | read | `run.py dev` also starts the worker, the scheduler and the outbox relay; admin panel on by default |
| `unittest` | on | JSON | ignored | test suite; startup guard off |
| `test`, `stage` | on | JSON | ignored | the runtime injects variables; startup guard on |
| `prod` | off | JSON | ignored | startup guard on; admin panel only with `ADMIN_ENABLED=true` |

**Startup guard** (every environment except `dev` and `unittest`). The application refuses to start, and names the offending variables, when `JWT_SECRET_KEY` is the public default or shorter than 32 characters, when `JWT_ISSUER` or `JWT_AUDIENCE` is the public default `api`, when `TOTP_ENCRYPTION_KEY` is the public default, when `FRONTEND_URL` is the development default or not `https`, when `FORWARDED_ALLOW_IPS` trusts every peer (`*`, `0.0.0.0/0` or `::/0`: every client could then choose its own address for the rate limits and the logs), or, with the admin panel enabled, when `ADMIN_PASSWORD` or `ADMIN_SECRET_KEY` is a default or shorter than 32 characters.

**App**

| Variable | Default | Notes |
|---|---|---|
| `ENVIRONMENT` | required | `dev`, `test`, `stage`, `prod`, `unittest` |
| `APP_NAME` | `api` | OpenAPI title, `app_info` metric and the mail templates' `app_name` |
| `APP_DESCRIPTION` | `API Description` | OpenAPI description |
| `APP_VERSION` | installed package version | `[project].version` in `pyproject.toml` is the only source; `0.0.0+unknown` without installed metadata |
| `API_PREFIX` | `/api/v1` | Path prefix of every module router and of the refresh cookie path (`<API_PREFIX>/auth`). Empty, or segments of `[A-Za-z0-9._~-]` without a trailing slash. `/`, `/health`, `/health/startup`, `/health/ready` and `/metrics` stay unprefixed |
| `FRONTEND_URL` | `http://localhost:5173` | Base of the links in emails: `http(s)://host[:port][/path]`, no userinfo, query or fragment; a trailing slash is ignored. Guarded outside `dev`/`unittest` |
| `FRONTEND_VERIFY_EMAIL_PATH` | `/user/email-bestaetigen` | Frontend page of the verification and email-change links, appended to `FRONTEND_URL` with `?token=`. Absolute path of non-empty segments, no scheme, host, query or fragment |
| `FRONTEND_RESET_PASSWORD_PATH` | `/user/passwort-zuruecksetzen` | The same for the password-reset link |
| `FRONTEND_INVITATION_PATH` | `/user/einladung` | The same for the organization invitation link |
| `CORS_ORIGINS` | `["http://localhost:5173"]` | JSON list of browser origins allowed with credentials. They also pass the login CSRF guard ([authentication.md](documentation/authentication.md#cross-site-requests)). `*` and values with a path are refused in every environment; outside `dev`/`unittest` every entry must be `https` |
| `HOST` | `0.0.0.0` | Bind address |
| `PORT` | `8000` | Bind port |
| `FORWARDED_ALLOW_IPS` | `127.0.0.1` | Comma-separated proxy addresses whose `X-Forwarded-For` and `-Proto` uvicorn trusts. Set it to the reverse proxy's addresses, or every client IP is the proxy's, and every per-address rate limit counts all clients together. `*` and catch-all networks are refused outside `dev`/`unittest` |
| `MAX_REQUEST_BODY_BYTES` | `1048576` | `1024..104857600`. Largest request body; a larger declared `Content-Length` or a longer chunked body gets 413 `content_too_large` |
| `GRACEFUL_SHUTDOWN_SECONDS` | `8` | `1..300`. After SIGTERM uvicorn stops accepting connections and waits this long for running requests, then cancels them. Keep it below the orchestrator's kill delay (Swarm `stop_grace_period`, default 10 s) |

**Database** (psycopg 3). Pool values are per process: every API process and every taskiq worker process has its own pool, so size PostgreSQL's `max_connections` for both.

| Variable | Default | Notes |
|---|---|---|
| `DB_HOST` | `localhost` | PostgreSQL host; the URLs are built in code with the driver `postgresql+psycopg` and the fixed role names ([Roles](documentation/database.md#roles)) |
| `DB_PORT` | `5432` | 1..65535 |
| `DB_NAME` | `api` | The application's database; `db bootstrap` creates it when it is missing |
| `DB_APP_PASSWORD` | `app_rw` | Secret. The password of `app_rw` (API, worker, relay; no DDL). Outside `dev`/`unittest` the startup guard refuses the default |
| `DB_OWNER_PASSWORD` | `app_owner` | Secret. The password of the schema owner `app_owner`: give it to the migrate job and `db bootstrap` only |
| `DB_READONLY_PASSWORD` | `app_ro` | Secret. The password of `app_ro` (read-only tools); `db bootstrap` sets it, `db check` logs in with it |

`db bootstrap` refuses the three default passwords outside `dev` and `unittest`. The superuser it runs as is never configured: `--superuser` (default `postgres`), with the password from `PGPASSWORD`, `~/.pgpass` or a prompt.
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
| `OUTBOX_POLL_SECONDS` | `5.0` | `0.1..60`. The outbox relay wakes on `NOTIFY outbox` and checks at least this often ([outbox.md](documentation/outbox.md)) |
| `OUTBOX_BATCH_SIZE` | `100` | `1..1000`. Outbox messages the relay sends per transaction |
| `RELAY_METRICS_HOST` | `127.0.0.1` | Address of the relay's Prometheus endpoint; a container sets `0.0.0.0` |
| `RELAY_METRICS_PORT` | `9001` | Port of the relay's Prometheus endpoint |
| `RUNTIME_RELOAD_SECONDS` | `30.0` | `1..300`. Every process reloads runtime flags and settings on an announced change and at least this often ([runtime-config.md](documentation/runtime-config.md)) |
| `AUDIT_SEAL_SECONDS` | `5.0` | `0.5..60`. How often the relay's sealer chains new audit events ([audit.md](documentation/audit.md)) |
| `AUDIT_RETENTION_DAYS` | `365` | `365..3650`. Closed audit chains older than this are deleted daily; the SQL function refuses less than 365 |
| `AUDIT_PII_RETENTION_DAYS` | `90` | `1..365`. Client IP and user agent of audit events are deleted after this |

The worker also reads `PROMETHEUS_MULTIPROC_DIR` (not a setting; default `<tmp>/taskiq-metrics`), where its processes write their metrics. The directory must start empty.

**Authentication**

| Variable | Default | Notes |
|---|---|---|
| `JWT_SECRET_KEY` | public placeholder | **Secret.** Guarded outside `dev`/`unittest`: not the default, at least 32 characters. Use a 256-bit random value. The algorithm is HS256, pinned in code |
| `JWT_ISSUER` | `api` | Claim `iss` of the access tokens, compared exactly on decode. No whitespace, at most 255 characters. Guarded outside `dev`/`unittest`: not the default; for example the API's public base URL. A change invalidates every access token (clients refresh) |
| `JWT_AUDIENCE` | `api` | Claim `aud`, compared exactly; a token with another value or a list is refused. Same rules and guard as `JWT_ISSUER`. The admin API's tokens have `<JWT_AUDIENCE>-admin` ([ADR 0021](documentation/adr/0021-admin-session-audience-and-step-up.md)) |
| `REFRESH_TOKEN_REUSE_INTERVAL_SECONDS` | `15` | `0..60`, `0` switches it off. Seconds after a rotation in which the previous refresh token may be presented once more (a refresh answer lost in transit) and gets a new pair instead of the family's revocation ([ADR 0015](documentation/adr/0015-refresh-token-reuse-interval.md)) |
| `ADMIN_SESSION_MAX_HOURS` | `8` | `1..24`. Absolute lifetime of an admin sign-in; refreshing never extends it ([authentication.md](documentation/authentication.md#admin-session)) |
| `ADMIN_SESSION_IDLE_MINUTES` | `10` | `2..60`. An admin session that issued no token (sign-in, refresh, step-up) for this long is revoked at its next refresh ([authentication.md](documentation/authentication.md#admin-session)) |
| `ADMIN_ACCESS_TOKEN_EXPIRE_MINUTES` | `5` | `1..15`, less than `ADMIN_SESSION_IDLE_MINUTES`. Lifetime of an admin access token, never past the session's end |
| `STEP_UP_MAX_AGE_MINUTES` | `5` | `1..30`. A `sensitive` platform permission needs a second factor shown within this many minutes, else 403 `step_up_required` ([authentication.md](documentation/authentication.md#step-up)) |
| `ARGON2_TIME_COST` | `3` | `>= 2` (OWASP minimum), validated in every environment |
| `ARGON2_MEMORY_KIB` | `65536` | `>= 19456` (OWASP minimum) |
| `ARGON2_PARALLELISM` | `4` | `>= 1` |
| `PASSWORD_HASH_CONCURRENCY` | `4` | `>= 1`. Concurrent Argon2 operations per process (the bound is N × this value with N processes); each needs `ARGON2_MEMORY_KIB` of RAM |
| `TOTP_ENCRYPTION_KEY` | public dev value | Secret. Base64 of exactly 32 bytes (`openssl rand -base64 32`); encrypts the TOTP secrets (AES-256-GCM). The startup guard refuses the default. A changed or lost key makes every enrolled authenticator unusable ([authentication.md](documentation/authentication.md#secrets-at-rest)) |
| `TOTP_ISSUER` | unset (`APP_NAME`) | `1..64` characters. The issuer an authenticator app shows |
| `RATE_LIMIT_ENABLED` | `true` | Switches every rate limit off when `false`; for diagnosis only. The limits themselves are in code next to the routes ([api.md](documentation/api.md#limits)) |

**Runtime settings.** These values are runtime settings, not `Settings` fields: the code declares each with its default and bounds, a variable `RUNTIME_<NAME>` (dots as underscores) replaces the default in a process, and an admin changes the value without a restart in the admin panel (step-up and a reason) or with `python -m app.cli setting set`. Precedence: code default < environment variable < admin panel. An invalid `RUNTIME_*` value stops the start; an unknown one is logged as a warning. Set the same variables for the API, the worker and the relay ([runtime-config.md → Precedence](documentation/runtime-config.md#precedence)).

| Setting (variable `RUNTIME_<NAME>`) | Default | Notes |
|---|---|---|
| `users.login_max_attempts` | `5` | `1..25`. Consecutive wrong passwords or MFA codes that set a timed lock |
| `users.login_lockout_seconds` | `900` | `60..86400`. Length of the timed lock |
| `users.cleanup_retention_days` | `30` | `1..365`. Days that ended sessions and closed email tokens are kept before the nightly cleanup deletes them; a session counts as ended when its family has ended |
| `auth.access_token_expire_minutes` | `15` | `5..60`. Lifetime of a user's access token, never past the session's end |
| `auth.refresh_token_expire_days` | `30` | `1..90`. Also the refresh cookie's `Max-Age`; never past the family's end |
| `auth.session_max_lifetime_days` | `90` | `1..365`. Absolute lifetime of a login: refreshing never extends a session past it; a value below the refresh lifetime cuts the refresh tokens short ([authentication.md](documentation/authentication.md#tokens)) |
| `auth.login_challenge_ttl_seconds` | `300` | `30..900`. How long a sign-in waits for the MFA code after the password matched |
| `auth.login_challenge_max_attempts` | `5` | `1..10`. Codes one sign-in challenge takes; wrong codes also count towards `users.login_max_attempts` |
| `core.idempotency_retention_hours` | `24` | `1..168`. Hours an `Idempotency-Key` and its stored response are kept; the hourly task `maintenance.idempotency_cleanup` deletes them within the next hour. Stored responses can hold personal data ([database.md](documentation/database.md#schema-idempotency_keys-core)) |
| `core.outbox_retention_hours` | `168` | `24..8760`. Sent outbox rows and inbox rows older than this are deleted daily |
| `core.job_run_retention_days` | `30` | `1..365`. Days the record of a task run and a sent admin dispatch is kept; `maintenance.jobs_cleanup` deletes older ones daily. The record holds no arguments |
| `core.dead_letter_retention_days` | `90` | `7..365`. Days a dead letter is kept, open or resolved; its arguments are ids that can name users ([redis.md](documentation/redis.md#dead-letters)) |
| `core.task_max_deliveries` | `5` | `2..50`. Deliveries of one task message (per attempt) before it is dead-lettered instead of run again; ends a crash loop |
| `config.frontend_analytics_enabled` | `false` | Public (`GET /api/v1/config`). The frontend loads its analytics |
| `config.frontend_log_level` | `warn` | Public. One of `debug`, `info`, `warn`, `error`, `silent`: the frontend's console and error-reporting level |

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
| `LOG_LEVEL` | `INFO` | Logs go to stdout only. taskiq's loggers never go below `INFO`. One module's level can change for up to an hour at runtime: `python -m app.cli log-level` or `PUT /api/v1/admin/config/log-levels/{target}` ([logging.md](documentation/logging.md#runtime-log-levels)) |
| `ACCESS_LOG_ENABLED` | `true` | The `http.access` event |
| `METRICS_ENABLED` | `true` | Mounts `GET /metrics` and records the HTTP metrics |
| `READINESS_TIMEOUT_SECONDS` | `2.0` | `> 0`, `<= 30`. Bound for each check of `GET /health/ready` |

Secrets never go into git. `.env` is a template, `.env.local` is git-ignored. A new setting goes into `config.py`, the `.env` template and these tables ([AGENTS.md → Definition of done](AGENTS.md#definition-of-done)). More on environments and secrets: [environment.md](documentation/environment.md).

## Commands

Run all commands from `backend/`. These are the gates; all of them must pass before a change is done.

```bash
uv run ruff check src tests run.py alembic           # lint
uv run ruff format --check src tests run.py alembic  # formatting
uv run ty check                                      # types ([tool.ty]; warnings fail too)
uv run pytest                                        # full suite and coverage gate, 4 parallel workers; needs Docker
uv audit --frozen                                    # known vulnerabilities of the locked dependencies
uv lock --check                                      # uv.lock matches pyproject.toml
```

More commands:

```bash
uv run ruff format src tests run.py alembic          # format; pass explicit paths, ruff also formats Markdown code blocks
uv run pytest tests/unit --no-cov                    # fast loop without Docker (a unit-only run cannot reach the coverage gate)
uv run pytest tests/integration -k "refresh" -x      # a subset
uv run alembic upgrade head                          # apply migrations to your local database
uv run python -m app.cli --env dev superadmin set <email>   # make an account a superadmin (documentation/permissions.md)
uv run alembic revision --autogenerate -m "add_x"    # new migration; ruff fixes and formats it, then review it
HYPOTHESIS_PROFILE=thorough uv run pytest --no-cov -o timeout=1800   # 10x generated examples, like the weekly CI run
HYPOTHESIS_PROFILE=mutation uv run --group mutation mutmut run       # mutation testing ([tool.mutmut]); then `mutmut results`
docker build -t api:latest .                         # image
```

Use `uv run ...`; never `pip install` or activate a virtualenv by hand. If `.venv` is broken, run `uv sync --reinstall`.

## Testing

- **Unit tests** (`tests/unit/`) need no Docker and run in seconds. If the code under test needs no database or Redis, it is a unit test.
- **Integration tests** (`tests/integration/`) use `TestClient` against Postgres and Redis Testcontainers. The schema comes from Alembic. The autouse `clean_db` fixture truncates every table before each test. Tasks run in-process, so a failing task fails the test.
- **Helpers** live in `tests/helpers.py`: `register`, `login`, `bearer`, `register_and_login`, the `Db` SQL helper, `run_task`, `log_events`, the `captured_emails` fixture's `CapturedEmails` and more. Add a shared helper there instead of copying one into a test module.
- **OpenAPI snapshot.** `tests/unit/core/openapi_snapshot.json` is the committed API contract. After an intended contract change, regenerate it and review the diff: `UPDATE_OPENAPI_SNAPSHOT=1 uv run pytest tests/unit/core/test_openapi_contract.py`.
- **Coverage.** `pytest` adds `--cov` through `addopts`; the threshold (`fail_under` in `[tool.coverage.report]`) applies to the full run.
- **Generated tests.** Schemathesis sends generated requests to every operation of the OpenAPI snapshot and checks each answer against it; Hypothesis property tests cover the pure security helpers; pytest-alembic checks the migrations revision by revision.
- **Order and time.** The order of the tests is random on every run (pytest-randomly prints the seed); a test that runs longer than `timeout` in `[tool.pytest.ini_options]` fails.
- **CI.** GitHub Actions runs the gates above on every pull request and push to `master` (`.github/workflows/ci.yml`) and the deep tests weekly (`weekly.yml`): ten times the generated examples, and mutmut ([ADR 0033](documentation/adr/0033-ci-on-github-actions-and-test-tooling.md)).

The strategy, fixtures and examples are in [documentation/testing.md](documentation/testing.md); the decision is [ADR 0007](documentation/adr/0007-test-split-unit-integration.md).

## Deployment

**Image.** `docker build -t api:latest .` builds two stages on `python:3.14-slim`: the builder runs `uv sync --frozen --no-dev` and installs the package, the runtime copies the virtualenv and the rest of the build context and runs as `appuser`. The entry point is `python run.py`; `ENVIRONMENT` must be injected. Hardening (digest-pinned base, cache mounts, read-only root file system) is [Roadmap I3](documentation/roadmap.md#i3-application-stack).

**Swarm stack.** `deployment/docker/api/docker-compose.yml` defines Traefik v2.11, Postgres 16, Redis 7, a one-shot `migrate` service, three API replicas, two taskiq workers and one scheduler (the taskiq dashboard was removed on 2026-12-22; the admin's Jobs pages replace it). `deployment/docker/monitoring/` holds Prometheus, Grafana, Loki, Tempo, Alloy and the exporters. `deployment/` is git-ignored in this repository, and it has not been updated for the `/api/v1` contract yet: the deploy round is a separate task (known issues 19 and 20, [Roadmap I2 and I3](documentation/roadmap.md#8-track-i-infrastructure-on-one-server)). The commands are:

```bash
docker swarm init                      # once
docker network create -d overlay --attachable monitoring
docker build -t api:latest .
docker stack deploy -c deployment/docker/api/docker-compose.yml --with-registry-auth prod
docker stack rm prod
```

Export `JWT_SECRET_KEY` in the shell that runs `docker stack deploy`; `docker stack deploy` does not read `.env`. The compose file fails the deploy when the value is missing. Set `DB_PASSWORD` (the Postgres container's superuser), `DB_APP_PASSWORD`, `DB_OWNER_PASSWORD` and `REDIS_PASSWORD` the same way; the stack does not run `db bootstrap` yet (deploy round). The stack sets `ADMIN_ENABLED=false`. These commands are untested in this documentation pass: agents never deploy.

## Documentation

| Page | What it covers |
|---|---|
| [modules.md](documentation/modules.md) | How-to: add a module, with a complete example |
| [module-features.md](documentation/module-features.md) | How-to: pagination, rate limits, idempotent routes and other features a module route can use |
| [general-structure.md](documentation/general-structure.md) | Architecture: composition roots, lifespan, request lifecycle, topology |
| [api.md](documentation/api.md) | Reference: routes, error format, status codes, response conventions |
| [authentication.md](documentation/authentication.md) | Authentication design, endpoints, locks, sessions, security posture |
| [permissions.md](documentation/permissions.md) | Declaring and checking permissions, platform roles and their assignments, the admin API, the `superadmin` command |
| [organizations.md](documentation/organizations.md) | Organizations, memberships, default roles and their assignments, invitations, row-level security, `require_org_permission`, the routes |
| [database.md](documentation/database.md) | Engine, sessions, tables, migrations |
| [redis.md](documentation/redis.md) | Cache, taskiq broker, retries, scheduler |
| [logging.md](documentation/logging.md), [monitoring.md](documentation/monitoring.md) | Logs, metrics, health, alerting |
| [development.md](documentation/development.md), [testing.md](documentation/testing.md) | Daily work and tests |
| [environment.md](documentation/environment.md), [docker.md](documentation/docker.md) | Environments, secrets, staging, container commands |
| [roadmap.md](documentation/roadmap.md) | The plan: module set, admin control plane, infrastructure, quality track |
| [adr/](documentation/adr/README.md) | Architecture decision records |

## Roadmap

The plan is in [documentation/roadmap.md](documentation/roadmap.md): milestones M0 (foundation) to M3 (features), track I (infrastructure on one server) and track Q (quality, supply chain, compliance). The roadmap, [Known issues](#known-issues) and [Open decisions](#open-decisions) are the whole backlog. The old phases 0 to 7 were replaced on 2026-12-10; the roadmap's last section maps each open item to its new place, and the done items are in the git history of this file.

## Known issues

The numbers are stable: other documents and ADRs refer to them. Closed issues stay in the list. The [Roadmap](documentation/roadmap.md) item of each open issue is in brackets.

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
- ~~11~~ `alembic/env.py` never overrides an injected `DB_*` variable. With `ENVIRONMENT=dev` it fills a missing one from `.env.local`; the owner kept that convenience (2026-11-22). The log line `Using postgresql+psycopg://app_owner:***@host:port/db` names the target, so a shell with a global `ENVIRONMENT=dev` cannot silently migrate the wrong database.
- ~~12~~ The `Dockerfile` healthcheck targets `/health`, which works with `METRICS_ENABLED=false`.
- ~~13~~ `ruff format --check` passes.
- ~~14~~ Not reproducible: the virtualenv runs Python 3.14.
- ~~15~~ Admin CSRF: sqladmin runs custom actions as `GET` requests. The admin session cookie is `SameSite=Strict`, `HttpOnly`, `Secure` outside `dev`/`unittest`, and expires 8 hours after login. A fail-safe Fetch Metadata guard answers 403 to every state-changing admin request that does not carry `Sec-Fetch-Site: same-origin`, a missing header included ([OWASP CSRF cheat sheet](https://cheatsheetseries.owasp.org/cheatsheets/Cross-Site_Request_Forgery_Prevention_Cheat_Sheet.html)). Browsers without the header (before the March 2023 baseline) cannot log in to the admin or run actions.
- ~~16~~ "Force password change" is enforced: `users.password_change_required` makes the account a restricted session (403 `password_change_required` on every `CurrentUser` route except the profile, the password change and the logouts) until a password change or reset clears it ([ADR 0016](documentation/adr/0016-forced-password-change-as-restricted-session.md)).
- ~~21~~ A message whose worker dies on every attempt no longer loops: the worker counts the deliveries of each attempt, and one delivered more than `core.task_max_deliveries` times (default 5) is acknowledged and stored as a dead letter instead of run. Every message that fails for good is a dead letter that an admin can replay or discard ([redis.md → Job tracking](documentation/redis.md#job-tracking), [ADR 0035](documentation/adr/0035-job-tracking-dead-letters-and-the-jobs-module.md)).
- ~~22~~ A retry that the scheduler failed to send is sent again. The cause was twofold: taskiq-redis reads overdue one-off schedules only on its first update, and taskiq's scheduler loop never sends a one-off schedule id a second time while the source still returns it. `OverdueListScheduleSource` stores each overdue retry again under a new id on every update ([redis.md → Retry schedules and the scheduler](documentation/redis.md#retry-schedules-and-the-scheduler)).
- ~~24~~ Retry schedules expire: the keys of a schedule live until the message's deadline (`max_age_seconds`, default one day after the relay sent it) plus a day. A retry that runs after the deadline is dead-lettered as `expired`; a task with time-sensitive effects sets a shorter `max_age_seconds`.
- ~~26~~ Reuse detection no longer ends before the session family does. A login's family has an absolute end, `auth.session_max_lifetime_days` (90) after the login; no rotated session expires after it, and the cleanup deletes a family's sessions only `users.cleanup_retention_days` after that end. A replayed rotated token is therefore either found (the family is revoked) or belongs to a family that has ended, whose tokens are all refused ([authentication.md](documentation/authentication.md#cleanup)).
- ~~28~~ The `.env` template is a startable dev configuration: every active line holds the `Settings` default, and settings that are unset by default, secrets, `ENVIRONMENT` and `APP_VERSION` are commented out instead of empty or fixed. `tests/unit/core/test_env_template.py` copies it to `.env.local`, builds the app with `ENVIRONMENT=dev` and checks that no setting differs from its default. The Quick start copies it again.
- ~~29~~ The core tests derive the expected tables and task names from `MODULES` (`Module.models`, `Module.tasks`) and check that no table or task exists outside a registered module; the tests of `users` and `auth` name their own tables and tasks. Adding a module changes only the OpenAPI snapshot, an intended contract change ([modules.md](documentation/modules.md#step-13-regenerate-the-openapi-snapshot)).
- ~~33~~ Cross-origin browser apps can read `Retry-After` and `X-Request-ID`: `CORSMiddleware` lists both in `Access-Control-Expose-Headers` (owner decision 2026-11-23).
- ~~45~~ The frontend invitation page follows the contract of 2026-12-13 (frontend phase 3, 2026-12-13): lookup and accept at `/invitations/...`, accept only with a signed-in account and the link token, the open invitations with accept and decline by id; no username or password form ([backend-contract.md, task 1](../frontend/documentation/backend-contract.md#backend-task-1-invitation-endpoints-new)).
- ~~46~~ An invitation can no longer offer a custom role that is deleted at the same moment (fixed 2026-12-19): creating it takes a share lock on the role after the invitation rows, so a concurrent delete either waits and sees the invitation (`role_in_use`) or wins, and the invitation answers 404 `role_not_found` ([organizations.md → Custom roles](documentation/organizations.md#custom-roles)).

**Open**

17. **Mitigated:** a locked account can be told apart by response time while the Argon2 queue is loaded: a refusal on a locked account waits like an average verify, but does not queue behind other password evaluations. Since the rate limits ([ADR 0013](documentation/adr/0013-rate-limiting-in-the-app-on-redis.md)) one address gets at most 10 samples per username per 15 minutes and 20 logins a minute, so a measurement needs many addresses. It stays open because distributed clients, and every client while Redis is unreachable (fail-open), are not bounded. [M1.3]
18. **Accepted risk:** `PUT /users/me/email` answers 409 `email_taken` when the new address belongs to another account, so a signed-in user who knows their password can test whether an address is registered. The owner accepted this: `POST /auth/register` reveals the same with its 409, and only the account holder (after the password check) can ask.
19. `/health/ready` is routed publicly by the Swarm stack; it should be reachable only from the orchestrator and monitoring. [I2]
20. On a Linux host shared by several users, the worker's default `PROMETHEUS_MULTIPROC_DIR` (`/tmp/taskiq-metrics`) is a predictable path in the shared `/tmp`: another local user can create it first, plant symlinks or alter the metric files. Containers, Windows and macOS (per-user temp directories) are not affected. The deploy round sets an explicit directory on a tmpfs. [I3]
23. `POST /auth/password/forgot` answers an unknown address after an empty commit, a known inactive or admin-locked account after an audit event, and a known active account after a token, an audit event and the outbox message: three timing classes, so the response time tells whether an address is registered and roughly in which state. The answer itself is always 202. **Mitigated** by the rate limits: 3 requests per hour per email address, from any client, and 5 per 15 minutes per client address, counted before the lookup, so one address can be measured three times an hour; enumerating many addresses still works from many clients. Not mitigated: while Redis is unreachable, the login request that sets a timed lock (the fifth wrong password) waits up to the broker's socket timeout (5 s) for the lock notice's enqueue, which shows that the account exists; the rate limits are off in that state too (fail-open). With an `Idempotency-Key`, every path commits at the same point, so a parallel request with the same key gets 409 `idempotency_key_in_use` for every address and does not add a fourth signal (`tests/integration/modules/auth/test_idempotent_routes.py`). Equal timing is not attempted. [M1.3]
25. **Accepted:** a refresh that fails with 401 clears the refresh cookie (same name and path). If that 401 reaches the browser after the response of a login made in parallel, it deletes the new login's cookie, and the user has to sign in again. This affects availability only.
27. **Accepted:** the lock-notice throttle is check, send, record, and not atomic. After a worker backlog several lock notices of one user can go out together, at most one per lock.
30. The Swarm stack sets no `FRONTEND_URL`, `CORS_ORIGINS` or `FORWARDED_ALLOW_IPS`. With `ENVIRONMENT=prod` the startup guard stops the API until `FRONTEND_URL` is a real `https` URL and `CORS_ORIGINS` lists only `https` origins, and the cookie, CORS and client-IP behaviour need the real values. Without `FORWARDED_ALLOW_IPS` every client has the proxy's address, so each per-address rate limit counts all clients together. [I2]
31. **Accepted (owner decision 2026-11-23):** the rate limits fail open. Every Redis error lets the request through: connection refused or reset, a connect, socket or pool-wait timeout, and error replies such as `READONLY` or `WRONGTYPE` (cashews raises each as `CacheBackendInteractionError`). A check without a configured store (code that runs outside the API lifespan, cashews' `NotConfiguredError`) and any other error answer 500. The first request after an error waits for it, about 1 s (connect, command and pool waits are each bounded to 1 s); then every check of that process skips Redis for 5 s and passes at once, so the limits stay off for up to 5 s after Redis is back. `rate_limit_fail_open_total` counts every request let through, and `rate_limit.fail_open` is logged at most once a minute per process. A refusal whose `Retry-After` cannot be read is still a 429, with the whole window as `Retry-After`. Filling Redis is a way to weaken the limits: with an evicting policy (`allkeys-lru`, which the Swarm stack's Redis uses) the logs are evicted silently and counting starts again, without any fail-open signal; with `noeviction` a full Redis keeps counting (Redis lets a script write past `maxmemory` once it has written, checked on Redis 7.4.12), but the cache and the broker on the same instance fail. A separate Redis for the counters and memory alerts are [Roadmap I3 and I5](documentation/roadmap.md#i3-application-stack) items. The account lock and the admission limiter still apply.
32. **Accepted (owner decision 2026-11-23):** a limit keyed by something others know can be used up by them. Because a refused request is recorded too (the n + 1 marker), about 4 forgot-password requests an hour keep one email address refused, for its owner as well. Each accepted request still mails the owner a fresh, valid reset link, so the owner can reset from the inbox. A 429 tells the requester that someone asked for a reset of that address within the last hour: activity, not whether an account exists (the limit counts unknown addresses the same way). The same holds for the per-recipient limits of the email change and the verification resend. NAT sharing affects the per-address limits: clients behind one address share them; the login's per-username limit is per address and username, so another address is not affected.
34. **Accepted (owner decision 2026-11-23):** parallel bursts can pass a rate limit by a few requests when they arrive at several API processes. The sliding-window log (cashews `slice_incr`) takes each hit's timestamp in the API process, and a hit counts only log entries up to its own timestamp; hits that reach Redis in another order than their timestamps miss each other's entries. Within one process the hits of a key are serialised, so a burst gets exactly the limit (`tests/integration/core/test_rate_limiting.py::TestParallel`; without the serialisation 3 to 7 of 10 parallel requests passed a limit of 2). Across processes the window is clock skew plus network jitter, so a burst that crosses the limit can pass it by about one request per other process. Exact counting needs the Redis server's clock inside the script (a short own Lua script, which leaves cashews' primitives) or cashews' fixed-window `incr` (exact under concurrency, but up to twice the limit at a window edge). Neither is worth it: a few extra attempts change nothing, the per-account lock stays exact, and cashews stays the basis. [D4 follow-up]
35. **Accepted (owner decision 2026-11-23):** a request with an `Idempotency-Key` that commits early (a password confirmation, for example) and then runs longer than 60 s before its response is stored is answered 409 `idempotency_outcome_unknown` to a retry, although it may still finish. No built-in route runs that long; there is no app-level request timeout yet ([Roadmap M0.8](documentation/roadmap.md#m08-http-hardening-carried-over)). [D9, M0.8]
36. A route that serves signed-in and anonymous callers alike (`OptionalUser`) scopes an idempotency key by user when the request carries a valid access token and by route when it does not. A retry whose token expired in between therefore runs again. No built-in route is affected: the marked routes either require a token or are called without one. [D9, M1.3]
37. Stored idempotent responses can hold personal data (the `UserResponse` of a registration or a profile change) and are deleted only by the hourly `maintenance.idempotency_cleanup`; while no scheduler runs, they stay longer than `core.idempotency_retention_hours`, like the sessions and email tokens of `auth.cleanup`. An account deletion flow (not built yet) must delete the user's rows (`scope = 'user:<id>'`). [D9, M1.4]
38. A login holds one pooled database connection while it waits for the admission limiter (`PASSWORD_HASH_CONCURRENCY`) and during the Argon2 verify: the username lookup starts the transaction, and `authenticate_user` commits only after a failure or a cleared lock. A burst of logins from many addresses can therefore use up the pool (`DB_POOL_SIZE` + `DB_MAX_OVERFLOW`, per process) and make other requests wait for `DB_POOL_TIMEOUT`. The rate limits and the admission limiter bound the burst, but do not remove the cause. [M1.3]
39. `PATCH /users/me` cannot clear `display_name`: an omitted field and an explicit `null` both keep the current value (`update_profile` ignores `None`). Telling them apart needs `model_fields_set` and is a contract change. [M1.4]
40. **Accepted for now:** `UserResponse` carries placeholder values (a fixed `preferences` object and an empty `profile_picture_url`). They stay until Roadmap M1.4 replaces them; do not build on them. The former `/auth/2fa/*` stubs were replaced by the second factor (Roadmap M1.0), the placeholders `roles` and `permissions` were removed with Roadmap M1.1: a user's platform permissions are served by `GET /api/v1/admin/permissions/me` with an admin access token.
41. **Accepted in the 2026-11 cleanup:** the admin user list keeps sqladmin's export on, which writes the list columns (username, email address, display name) of every user. Only a signed-in admin can use it. [D2]
42. An email address with non-ASCII characters in the local part or the domain passes validation (`EmailStr` uses `email-validator` with SMTPUTF8 allowed, checked with pydantic on 2026-12-09). Whether the SMTP server and `fastapi-mail` deliver to such an address is untested. [M2.4]
43. **Accepted for now (2026-12-11):** wrong MFA codes count towards the timed lock like passwords, and an expired lock starts a new series. Someone who knows the password therefore gets `users.login_max_attempts` code guesses per `users.login_lockout_seconds` without end: about 480 a day with the defaults, a chance of roughly 0.14 % a day to hit one of the three valid TOTP codes. A cumulative counter of failed codes that only a right code or an admin resets (NIST SP 800-63B-4 3.2.2) would close it. [M1.3]
44. **Accepted for now (2026-12-12):** permission cache: introduce only when the metric shows a need. Platform and organization permissions are resolved from PostgreSQL on each check, one indexed query for the roles, and the result is reused for the whole request. The histogram `authz_resolve_seconds{scope}` measures the resolution ([monitoring.md](documentation/monitoring.md#api-metrics)). Always correct inside the transaction, exact time boundaries and no invalidation path outweigh the cost of one indexed query per protected request ([organizations.md](documentation/organizations.md#one-resolution-per-request)). The versioned Redis cache of ADR 0022 and ADR 0023 is no longer planned.
47. **Accepted for now (2026-12-19):** the sqladmin panel keeps its shared login (`ADMIN_USERNAME`, `ADMIN_PASSWORD`) and its old behaviour: its actions write audit events with the actor type `admin` but no person, because the panel knows none, and they skip the guard rules of the admin API (own account, platform accounts); the admin API's actions name the admin and apply them ([authentication.md → Admin panel](documentation/authentication.md#admin-panel)). ForwardAuth with the admin session replaces the login. The admin session itself has an idle timeout (`ADMIN_SESSION_IDLE_MINUTES`) and an 8-hour end; the sqladmin login keeps its own 8-hour cookie without one. In path mode the admin API is reachable from the public host. [M2.6, I4]
48. **Accepted for now (2026-12-19):** the search of `GET /api/v1/admin/users` (`q`) is a case-insensitive substring match (`lower(...) LIKE '%...%'`) on the username, the email address and the display name: a sequential scan of `users` for every search. Fine for the user counts of a boilerplate; a trigram index (`pg_trgm`, a new extension) makes it indexed when a deployment needs it. The same holds for its `total` (a `count(*)` per page), for the sorts by `created_at`, `last_login_at` and `display_name` and for the time filters (`created_from`/`_to`, `last_login_from`/`_to`, `never_logged_in`, added 2026-12-20): measured on 200,000 users, 12 ms for the count, 22 to 40 ms for an unindexed sort and 14 ms for a filtered page with its count (1.5 to 4 ms with an index; not added, because an index on `last_login_at` turns every login's update of `users` into a non-HOT update); `username`, `email` and the default order use an index ([ADR 0017, amendment](documentation/adr/0017-cursor-pagination.md#amendment-2026-12-19-sorting-and-a-total-count)). [M1.4]

## Open decisions

Decisions deliberately deferred. A decision that is taken gets an ADR, and its row then links to it. Do not resolve one silently in code.

| # | Topic | Options | Current lean |
|---|---|---|---|
| D1 | Error response format | keep the `success/data/error/metadata` envelope, or RFC 9457 `application/problem+json` | **Decided 2026-11-16:** RFC 9457 for errors, plain typed responses for success, API under `/api/v1`. See [ADR 0002](documentation/adr/0002-rfc9457-errors-plain-responses-api-v1.md) (implemented) |
| D2 | Admin panel | keep `sqladmin` and harden it, or remove it from the boilerplate | **Decided 2026-12-10:** one admin UI in the SPA, reachable only over WireGuard; sqladmin stays, embedded as an iframe behind ForwardAuth, writable outside `prod` and in `prod` only for an allowlist of tables. ADR 0021 follows with [Roadmap M2.6](documentation/roadmap.md#m26-admin) |
| D3 | Authorization model | generic RBAC/permissions tables in the boilerplate, or leave `roles`/`permissions` placeholders | **Decided 2026-12-10:** dual-scope RBAC (platform and organization) in the database, permissions declared by modules, none in the JWT. **Refined 2026-12-11:** no authorization package or service; fixed role sets, several roles per member, groups, resource grants. See [ADR 0022](documentation/adr/0022-permissions-platform-roles-and-declared-permissions.md) (accepted 2026-12-12, built with [Roadmap M1.1](documentation/roadmap.md#m11-permissions); [permissions.md](documentation/permissions.md)) and [ADR 0023](documentation/adr/0023-organizations-roles-groups-and-resource-access.md) (accepted 2026-12-19 with the last slice of [Roadmap M1.2](documentation/roadmap.md#m12-organizations); amended 2026-12-12, 2026-12-13 and 2026-12-19: slices, row-level security only inside one organization, no permission cache, invitations create no account, the transfer by the holder, no edit of one's own role, owners never in groups; [organizations.md](documentation/organizations.md)) |
| D4 | Rate limiting placement | in-app (`limits` + Redis) plus Traefik, or gateway only | **Decided 2026-11-23:** in the app, a core helper on cashews' Redis primitives (no `limits`), fail-open, keys as HMACs; Traefik's coarse per-address limit in the deploy round. See [ADR 0013](documentation/adr/0013-rate-limiting-in-the-app-on-redis.md) (implemented) |
| D5 | CI platform | GitHub Actions, GitLab CI, other | **Decided 2026-12-12:** GitHub Actions; `ci.yml` runs the gates on every pull request and push to `master`, `weekly.yml` the deep tests (10x Hypothesis examples, mutmut). See [ADR 0033](documentation/adr/0033-ci-on-github-actions-and-test-tooling.md) (implemented) |
| D6 | Type checker | mypy strict as the gate with `ty` advisory, or pyright | **Decided 2026-11-22, revised 2026-12-11:** `ty` is the only type gate; mypy and pyright are gone. See [ADR 0030](documentation/adr/0030-type-checking-with-ty.md), which supersedes [ADR 0011](documentation/adr/0011-type-checking-mypy-and-pyright-strict.md) |
| D7 | Repository layout | monorepo README at the root plus this file, one AGENTS.md per package | root overview and per-package files (in place) |
| D8 | License and compliance scope | internal, or open source; whether CRA/NIS2 deliverables (SBOM, SECURITY.md, reporting process) are mandatory | treat as mandatory for an industrial product |
| D9 | Idempotency keys | implement in the boilerplate now (the frontend blueprint requires them) or later | **Decided 2026-11-23:** now, opt-in per route with `Idempotent`; key rows in PostgreSQL in the transaction of the business write, no Redis lock; 422 on a payload mismatch, 409 while running. See [ADR 0014](documentation/adr/0014-idempotency-keys-in-postgres-same-transaction.md) (implemented) |
| D10 | Primary key strategy | UUIDv4, UUIDv7, bigint | **Decided 2026-11-22:** UUIDv7 generated in Python (`uuid.uuid7()`), a module may opt out to UUIDv4 per table. See [ADR 0012](documentation/adr/0012-schema-conventions-uuidv7-value-enums-usernames.md) (implemented) |
| D11 | Deployment target | Docker Swarm (current), Kubernetes, both | **Decided for now 2026-12-10:** Swarm on one server; revisit with high availability on three or more servers ([Roadmap I8](documentation/roadmap.md#i8-later-high-availability-on-several-servers)) |
| D12 | Password hashing library | keep `argon2-cffi` directly, or `pwdlib` (FastAPI tutorial default, bcrypt upgrade path) | keep `argon2-cffi` |
| D13 | Public rendering of news pages | server-side rendering, regenerating static pages on publish, or HTML rendered by the backend for the public routes | undecided ([Roadmap M3.3](documentation/roadmap.md#m33-news)) |
| D14 | Uptime monitoring placement | Uptime Kuma on a second small server, or an external monitoring service | outside the application server, otherwise it cannot see the server fail ([Roadmap I5](documentation/roadmap.md#i5-observability)) |
| D15 | Offsite backup target | an S3-compatible provider in the EU, a second server | undecided; never the Garage on the same server ([Roadmap I6](documentation/roadmap.md#i6-backup-and-disaster-recovery)) |
| D16 | Certificates for the admin host names | ACME DNS-01 with a DNS provider API, an internal CA | DNS-01; provider undecided ([Roadmap I4](documentation/roadmap.md#i4-admin-plane-over-wireguard)) |
| D17 | AI conversations and personal data | store conversations with a retention or not at all; redact personal data (Presidio) before it reaches the provider or not | undecided ([Roadmap M3.4](documentation/roadmap.md#m34-ai)) |
| D18 | Mail provider | outbound SMTP and the IMAP mailbox for support: one provider or two | undecided ([Roadmap M3.2](documentation/roadmap.md#m32-support)) |

## Standards and references

- OWASP API Security Top 10 (2023), OWASP ASVS 5.0, OWASP Cheat Sheets: REST Security, Password Storage, JWT
- RFC 8725 (JWT Best Current Practices), RFC 9457 (Problem Details), RFC 9562 (UUIDv7), RFC 9745 (Deprecation header), RFC 8594 (Sunset header)
- OpenTelemetry HTTP semantic conventions; W3C Trace Context
- The Twelve-Factor App and the "Beyond the Twelve-Factor App" additions (API first, telemetry, auth)
- FastAPI docs: Bigger Applications, Dependencies with yield, OpenTelemetry, Deployment with Docker
- Docker build best practices; uv Docker integration guide; SLSA v1.2; CycloneDX 1.7
- EU Cyber Resilience Act (Regulation (EU) 2024/2847); NIS2 (NIS2UmsuCG in Germany); ISO/IEC 27001:2022
