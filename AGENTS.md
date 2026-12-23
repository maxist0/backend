# AGENTS.md — backend

Guidance for coding agents (Claude Code, Codex, Cursor, Copilot) and humans working in this repository. This file is the single source for backend conventions. Overview, quick start, configuration, roadmap and known issues are in [README.md](README.md); link to them, do not duplicate them here. Decisions are recorded as ADRs in [documentation/adr/](documentation/adr/README.md). Topic pages are in [documentation/](documentation/).

## Project in one paragraph

A **module boilerplate** on FastAPI: async SQLAlchemy 2 on PostgreSQL 18, Redis (taskiq broker and results, cache; refresh tokens live only in Postgres), taskiq for background jobs, structlog and Prometheus for observability, Docker Swarm for deployment. Python **3.14** is the target. A stable **core** carries user management, scaling and the other production features. Someone building a web app **adds modules and never edits the core**. The repository contains **no business features**. The plan is in [documentation/roadmap.md](documentation/roadmap.md), gaps in [Known issues](README.md#known-issues). Decisions not yet taken are in [Open decisions](README.md#open-decisions); do not pre-empt them in code.

## Simplicity first

- Build no machinery for cases that do not exist yet (for example a router mounted under several prefixes). Every abstraction needs a user today.
- Prefer the standard or library mechanism over custom code. Prefer custom code over a new dependency only when it is a few lines.
- Before structural changes, ask clarifying questions first. Agents return a "Clarifying questions" block ([agent standard §2](../.claude/agent-standards.md)).

## Golden rules

1. Async only. Never call sync DB, Redis, SMTP or HTTP from request handlers or tasks.
2. Read before you write: `src/app/core/config.py`, `src/app/core/errors.py`, `src/app/core/__init__.py`, and the module you touch.
3. Every value that could differ per environment comes from `Settings`, or is a runtime setting whose default a `RUNTIME_*` variable can replace ([runtime-config.md → Precedence](documentation/runtime-config.md#precedence)). No hard-coded URLs, TTLs, limits, origins or secrets.
4. Never commit secrets, `.env.local`, or real credentials. `.env` is a tracked template: non-secret defaults, secrets commented out or empty.
5. Generate migrations, never apply them outside your local database. Never edit an applied migration.
6. No new dependency without stating why and checking it is maintained (see "Do not use").
7. Tests are part of the change. A feature without tests is not done.

## Setup and commands

```bash
uv python install 3.14 && uv sync          # install (creates .venv with dev group)
docker compose -f compose.dev.yaml up -d --wait   # local Postgres and Redis
uv run python -m app.cli --env dev db setup # roles, database, migrations (URLs from .env.local); later: db migrate, db check
uv run python run.py dev                    # API on :8000 + taskiq worker + scheduler, reads .env.local
uv run ruff check src tests run.py alembic   # lint (ruff pinned in the lint group)
uv run ruff format src tests run.py alembic  # format; explicit paths, ruff would also format Markdown code blocks
uv run ty check                             # types ([tool.ty] in pyproject.toml; warnings fail too); the same checker as the VS Code extension
uv run pytest tests/unit --no-cov           # fast loop, no Docker; the coverage gate applies only to the full run
uv run pytest                               # full suite (unit + integration, coverage gate); needs Docker; only on the user's order (Boundaries)
uv run pytest tests/integration -k "refresh" -x
uv audit --frozen                           # known vulnerabilities of the locked dependencies
HYPOTHESIS_PROFILE=mutation uv run --group mutation mutmut run   # mutation testing ([tool.mutmut]); weekly in CI
uv lock --check                             # uv.lock matches pyproject.toml
uv run alembic revision --autogenerate -m "describe_change"   # after model changes; ruff fixes and formats it (alembic.ini hooks), then review the file
docker build -t api:latest .                # image
```

`pytest` adds `--cov` and four pytest-xdist workers (`-n 4 --dist worksteal`) through `addopts` (`pyproject.toml`); each worker starts its own Postgres and Redis containers, and `-n 0` runs in one process. A unit-only run cannot reach the coverage threshold, so pass `--no-cov` for it. Use `uv run ...`; never `pip install` or activate a virtualenv by hand. If `.venv` is broken, `uv sync --reinstall`.

## Where things are

The annotated file tree is in [README → Project layout](README.md#project-layout). The public core facade is `src/app/core/__init__.py` (`__all__` is the full list). Deployment files are under `deployment/docker/`.

## Core vs modules

- `src/app/core/` is the infrastructure. `src/app/modules/` holds the modules. Eight modules are built in: `users` (the account and everything the signed-in user manages under `/users/me`: profile, password, email, MFA, and the account's data: credentials, sessions, email tokens, MFA methods), `auth` (the sign-in flows under `/auth`: register, login with its MFA step, refresh, logout, password reset, email verification), `permissions` (the admin API of the platform roles, the catalogue and the `superadmin` command), `organizations` (organizations, memberships, the default and custom roles, groups and the role assignments under `/orgs`, invitations under `/orgs` and `/invitations`, the admin lookup under `/admin/organizations`, `require_org_permission`, [documentation/organizations.md](documentation/organizations.md)), `audit` (the admin search, chain status and verification of the audit trail under `/admin/audit`, and its sqladmin views), `config` (the admin API of runtime log levels, kill switches, flags and settings under `/admin/config`, each change with step-up and a reason, and the public frontend configuration `GET /config`, [documentation/runtime-config.md](documentation/runtime-config.md#the-admin-api)), `jobs` (the admin plane of the background work under `/admin/jobs`: overview, runs, dead letters with replay and discard, schedules with pause, resume and run now, manual starts of the modules' `AdminJob`s and the task catalogue; each change with step-up and a reason, [ADR 0035](documentation/adr/0035-job-tracking-dead-letters-and-the-jobs-module.md)) and `admin` (the manifest the admin panel builds its sidebar from, `GET /admin/manifest`, and the external tools of the panel, [ADR 0021](documentation/adr/0021-admin-session-audience-and-step-up.md#amendment-2026-12-21-manifest)). The audit trail itself is core: every module writes to it with `record_audit` ([documentation/audit.md](documentation/audit.md)). So is the platform-role primitive: the table, the resolution and the check are in `app.core.permissions` ([documentation/permissions.md](documentation/permissions.md)). See [ADR 0008](documentation/adr/0008-module-layout-and-users-auth-split.md) and [ADR 0032](documentation/adr/0032-code-follows-the-url-split.md).
- **Imports point one way: `core ← users ← auth ← permissions ← organizations ← audit ← config ← jobs ← admin ← app modules`.** The core never imports from `app.modules`; `users` never imports `auth`; a module never imports a module that depends on it. Modules import infrastructure from `app.core`, and `CurrentUser`, `OptionalUser`, `User` from `app.modules.users`.
- **The code follows the URL.** Everything the signed-in user manages lives under `/users/me/...` and in the module `users`; the sign-in flows live under `/auth/...` and in the module `auth`. The account's data and its building blocks (password check and lockout, session revocation, email tokens, MFA checks, the mails) are in `users`, so `auth` imports `users` and never the other way round ([ADR 0032](documentation/adr/0032-code-follows-the-url-split.md)).
- `app.core` is a facade. Modules import only from `app.core`, never from its submodules; `tests/unit/core/test_import_direction.py` enforces it. Importing `app.core` reads no settings and opens no connection.
- Inside the core it is the other way round: a core file imports the submodule it needs (`from app.core.config import Settings`), never the `app.core` facade, and a file in a core package (`idempotency/`) imports its siblings, never its own package `__init__`. The same test enforces it.
- An app built on this boilerplate adds modules. If a task seems to need a core edit, stop and ask: either the core has a gap (a core change with an ADR) or the code belongs in a module.

## Module layout

Every module uses the same file names, and only these. A module creates the files it needs; it never adds other names. Code that fits none of them is infrastructure (core) or a sign the module should be split. `tests/unit/core/test_module_layout.py` enforces the vocabulary.

```
src/app/modules/<name>/
  __init__.py       module = Module(...) and the module's public exports
  router/           HTTP routes: thin, typed, one service call each; always a package (below)
  schemas.py        Pydantic request/response models
  service.py        business logic; owns the transaction
  crud.py           database queries; no business rules, never commits
  models.py         SQLAlchemy models
  dependencies.py   FastAPI dependencies
  errors.py         AppError subclasses with the module's error codes
  tasks.py          taskiq tasks (`@task`)
  admin.py          sqladmin views (registered through `Module.admin`); in the module `admin` it holds the admin tools (`AdminTool`, `TOOLS`)
  templates/        email templates (never named `base.html`; that is the core layout)
```

`router` is always a package, one file per route, named after the route ([ADR 0032](documentation/adr/0032-code-follows-the-url-split.md)). `service.py`, `crud.py` and `schemas.py` may each become a package of the same name when the file grows past about 500 lines ([ADR 0018](documentation/adr/0018-service-and-crud-packages.md)); `users` and `auth` do this for `service` and `crud`:

```
src/app/modules/<name>/
  router/
    __init__.py     router = APIRouter(prefix=..., tags=...) and include_router(...) of each file; no routes. A file whose route path is "" needs the prefix on include_router, not on the router (FastAPI refuses both empty)
    _shared.py      helpers used by several route files (cookies, response builders); imports no sibling
    me.py           one file per route or one route's steps (`login.py` holds `/login` and `/login/mfa`)
  service/
    __init__.py     re-exports the public names and lists them in `__all__`; no logic
    _shared.py      helpers used by several flows; imports no sibling
    login.py        one file per use case or flow (`registration.py`, `sessions.py`, ...)
  crud/
    __init__.py     re-exports every query function
    sessions.py     one file per table or topic (`email_tokens.py`, `audit.py`, ...)
```

- Split the router by route, the service by use case and crud by table. Keep a layer either a file or a package, never both, and keep the package flat (no subfolders).
- Callers outside the package keep `from app.modules.<name> import service` and call `service.<name>(...)`; a service file calls crud as `crud.<name>(...)` through the package.
- A file inside the package imports from its sibling files (`from app.modules.<name>.service._shared import audit`), never from its own package `__init__`. Helpers used by several files drop the leading underscore; helpers used by one file keep it.
- A test that monkeypatches a name patches the file that uses it (`app.modules.users.service.credentials.verify_password`); patching the package only reaches callers outside it.
- `tests/unit/core/test_module_layout.py` and `tests/unit/core/test_import_direction.py` enforce these rules.

## Adding a module

Step by step with a complete example: [documentation/modules.md](documentation/modules.md); pagination, rate limits and idempotent routes: [documentation/module-features.md](documentation/module-features.md). The rules:

- `__init__.py` defines `module = Module(name=..., router=..., ...)`. `Module` is a frozen dataclass; everything but `name` and `router` is optional: `models`, `tasks`, `can_disable`, and the declarations `permissions`, `flags`, `runtime_settings`, `audit_events`, `audit_failures`, `entities` (kinds of objects others may name, with a label resolver), `audit_refs` (audit `details` keys that hold such an id), `topics`, `subscriptions`, `notifications`, `user_data` and `admin` (an `AdminContribution` with the sqladmin `views`, sidebar entries, jobs and an admin router). Each declared name carries the module's prefix (`<module>:` for permissions, `<module>.` otherwise); table and rules in [modules.md → What a module declares](documentation/modules.md#what-a-module-declares), [ADR 0020](documentation/adr/0020-module-contract-v2.md), [ADR 0034](documentation/adr/0034-entity-references-and-audit-search.md). The router carries its own `prefix` and `tags`.
- Register it in `MODULES` in `src/app/modules/__init__.py`, after the modules it depends on. There is no auto-discovery. `build_registry(MODULES)` checks every declaration at startup of the API and the worker; a broken one stops both with `RegistryError`. `create_app()` mounts every module router under `settings.API_PREFIX` (default `/api/v1`); the worker imports `module.tasks`, Alembic imports `module.models`, the admin registers `module.admin.views`.
- Autogenerate a migration, review it, apply it locally only.
- Tests go under `tests/unit/modules/<name>/` and `tests/integration/modules/<name>/`. Module-specific fixtures go into a `conftest.py` there; never edit the root `conftest.py`.

## Architecture rules

- Layering inside a module: `router → service → crud → models`. Routers never query the DB; services never build HTTP responses; crud contains no business rules. Create only the files the module needs.
- The service owns the transaction (unit of work). crud never calls `commit()` or `rollback()`; it may `flush()` to get generated values or to raise an `IntegrityError` where the service maps it. The service ends each use case with one `await db.commit()`; background work is an outbox message published before that commit (`publish(db, topic, **ids)`, [outbox.md](documentation/outbox.md)), never a `kiq()` after it. A second commit inside a use case needs a comment saying why: writes that a following error would roll back (failed-login counters, audit events), a row lock that must not last over Argon2, batches. `get_db` never commits. A service behind a route marked `Idempotent` never ends the request's transaction with `rollback()` on its success path, because the rollback discards the request's key row: end a read transaction (before Argon2, for example) with `commit()`. A rollback right before raising an error is fine. `tests/unit/core/test_crud_transactions.py` enforces the crud rule for every module.
- Routers are thin: validate via Pydantic, call one service function, return a typed response. Every route declares `response_model` (or a return annotation), `status_code`, `summary` and the error `responses` it can produce.
- A list route takes `page: Pagination`, its crud function calls `paginate(...)` with the caller's filters in the statement, and it returns `Page[XResponse]` (all from `app.core`; [module-features.md](documentation/module-features.md#listing-with-pagination)). No offset paging, no unbounded lists.
- Every route that creates something or has a side effect carries `Idempotent` from `app.modules.users` as the **last** entry of `dependencies`, after at least one rate limit: `dependencies=[rate_limit(...), Idempotent]` ([ADR 0014](documentation/adr/0014-idempotency-keys-in-postgres-same-transaction.md), [module-features.md](documentation/module-features.md#making-a-route-idempotent)). The marker checks only the account state of the bearer token's user, and a replay skips everything after it: every authorisation check that must also hold for a retry (role, permission, membership) is a route-level dependency listed before `Idempotent`. Only for routes whose answer depends on nothing but user, method, path, query and body (another credential such as an API-key header or a cookie would land in the shared route scope). A route whose answer must not reveal state commits at the same point on every success path. Never on a route whose response carries credentials (tokens, `Set-Cookie`), never on GET, and not on routes idempotent by nature (logout). The core adds the header and the idempotency errors to the route's OpenAPI; do not list them. On a module's admin router the marker is `AdminIdempotent` instead. `tests/unit/core/test_idempotency.py` checks the order and the marker for every module.
- Dependencies use `Annotated`: `db: DbSession`, `user: CurrentUser`. Never instantiate `AsyncSession` yourself. Use `Depends(..., scope="function")` only when cleanup must happen before the response is sent.
- Lifespan is the only startup/shutdown mechanism. No `on_event`, no work at import time.
- No shared base classes for crud/service; keep modules explicit and standalone.
- User hooks for modules are the `CurrentUser`/`OptionalUser` aliases only (plus the route helpers `by_user`, `Idempotent` and `require_platform_permission`); a module's admin router uses `AdminUser`, `AdminIdempotent` and `by_admin_user` instead, because it takes only admin access tokens (`admin_access`, [ADR 0021](documentation/adr/0021-admin-session-audience-and-step-up.md)). `CurrentUser` answers 403 `password_change_required` while a forced password change is pending, so a route with it lists `PasswordChangeRequiredError` (from `app.modules.users`) in its `responses`; `OptionalUser` treats such an account as anonymous. `CurrentUserAllowPasswordChange` and `IdempotentAllowPasswordChange` are for the built-in password and profile routes only ([ADR 0016](documentation/adr/0016-forced-password-change-as-restricted-session.md)). A module declares its permissions, flags and runtime settings in its `Module`. Flags and runtime settings work now: read them with `flag_enabled(name, user_id=..., org_id=...)` and `runtime_setting(name, type)` from `app.core` at the point of decision, never at import ([documentation/runtime-config.md](documentation/runtime-config.md)). A value an operator may tune while the system runs (a limit, a lifetime, a retention) is a runtime setting with bounds and a description, not a `Settings` field; its default can be set per deployment with `RUNTIME_<NAME>` (precedence: code < environment < admin panel). An admin route that needs a platform permission lists `require_platform_permission("<module>:<resource>.<action>")` before `AdminIdempotent` (a `sensitive` permission adds the step-up, 403 `step_up_required`, and the route lists `StepUpRequiredError`); a permission is declared in `Module(permissions=...)` and checked from PostgreSQL on every request, never read from the token ([documentation/permissions.md](documentation/permissions.md)). A route under `/orgs/{org_id}/...` lists `require_org_permission("<module>:<resource>.<action>")` before `Idempotent` and takes `member: OrgMember`, both from `app.modules.organizations`: a non-member gets 404, a member without the permission 403, and the permissions are read from PostgreSQL once per request, never cached ([documentation/organizations.md](documentation/organizations.md#checking)). Do not build a role, flag or settings mechanism of your own in a module, and write no kill-switch check: the core puts one on the module's routes and tasks. MFA belongs to `users` (setup) and `auth` (login step) ([authentication.md](documentation/authentication.md#mfa)); a module that needs proof of it reads the `amr` claim (`TokenData.amr`), never its own check.

## Errors and responses

- Routes return typed Pydantic models directly. There is no envelope.
- Errors are RFC 9457 `application/problem+json`: `type` (`about:blank` or a docs URL), `title`, `status`, `detail`, a stable machine-readable `code` and `request_id`. A 422 adds `errors[]` with `field`, `code` and `message`. See [ADR 0002](documentation/adr/0002-rfc9457-errors-plain-responses-api-v1.md).
- Services raise `AppError` subclasses: `BadRequest`, `Unauthorized` (sets `WWW-Authenticate`), `Forbidden`, `NotFound`, `Conflict`. A module's errors subclass them and set their own `code`.
- No `(value, err)` tuple returns. No `try/except Exception` in routes. No `start_time` or `request` plumbing through services.
- The API is versioned under `/api/v1`. `/health`, `/health/startup`, `/health/ready` and `/metrics` stay unprefixed.
- REST nouns, plural, kebab-case paths; actions as sub-resources (`/auth/password/reset`).
- Status codes: 200 read/update, 201 create, 204 delete, 400 bad input, 401 missing or invalid credentials, 403 authenticated but not allowed, 404, 409 conflict, 422 validation, 429 rate limited, 500 never with internals.
- Timestamps RFC 3339 in UTC; IDs are UUID strings.
- Never expose stack traces, SQL or internal identifiers in responses.

## Code style

- Ruff for lint and format, ty for types (`src`, `tests`, `run.py`, `alembic/env.py`; [ADR 0030](documentation/adr/0030-type-checking-with-ty.md)). All code must pass both. ty checks for Linux (`python-platform`), the platform of CI and the images, also on Windows: Windows-only code sits behind `if sys.platform == "win32":`, which ty understands (a `skipif` marker it does not). A suppression names its rule and gives the reason on the same line: `# ty: ignore[rule]  # reason`, `# noqa: CODE - reason`. ty ignores `# type: ignore`. No `Optional[X]` (use `X | None`), no `List`/`Dict`/`Tuple` from typing, no naive `datetime.now()` (use `utcnow()` from `app.core`), no `print`, no commented-out code, no `assert` outside tests.
- Type every parameter and return value. `Any` needs a comment explaining why.
- Pydantic v2 only: `model_config = ConfigDict(...)`, `field_validator`, `model_validator`, `model_dump(mode="json")`. Request models set `extra="forbid"`. Separate create, update and response models, named `CreateXRequest`, `UpdateXRequest`, `XResponse`; never return ORM objects.
- Naming: `snake_case` functions and modules, `PascalCase` classes, `UPPER_SNAKE` constants, schemas suffixed `Request`/`Response`, exceptions suffixed `Error`.
- Structured log events, not messages: `logger.info("auth.login_success", user_id=str(user.id))`. Event names are `area.action`.
- Imports are absolute: `from app.core import DbSession`, `from app.modules.users import CurrentUser`. No circular imports.

## Comments and docstrings

House style, enforced by ruff (rule sets `D` with the google convention, and `ERA`).

- English throughout. Google-style docstrings (`Args:`, `Returns:`, `Raises:`) with single backticks. An example is `token_link` in `src/app/modules/users/service/mail.py`.
- Docstrings are required on public functions and classes in `core/` and on service functions. Route docstrings are user-facing: they render in Swagger.
- A docstring is one summary line, plus `Args:`/`Returns:`/`Raises:` where the function is public or its arguments are not obvious; a private helper usually needs only the summary line. Reasoning longer than a few lines (lock order, timing, commit points, a flow's edge cases) lives once in the topic page under `documentation/`, and the docstring links its section (`See documentation/authentication.md#serialisation.`). Route docstrings, Pydantic model docstrings and `Field(description=...)` render in OpenAPI and are written for API consumers.
- An inline comment explains only a WHY the code cannot express: a security invariant, a lock order, a library quirk with a source link, or a non-obvious bound.
- Forbidden:
  - file-path header comments (`# src/app/...`);
  - banner and section separators (`# -----`);
  - comments that restate the code;
  - review, phase or finding IDs in code (`Phase 0 fix 6`, `review 2026-11`, `NEW-3`, `BE-10`). They belong in commit messages and ADRs;
  - TODOs without an issue reference;
  - commented-out code;
  - legacy typing (`Optional`, `Dict`, `List`, `Tuple`).

## Security rules

- Passwords: `argon2-cffi` via `hash_password`/`verify_password` in `src/app/core/security.py`. Never store or log a plaintext password or token; tokens at rest are SHA-256 (`hash_token`).
- JWT via `PyJWT` with an explicit `algorithms=[...]` list (HS256, pinned in `src/app/core/security.py`). Never read the algorithm from the token.
- Refresh tokens live only in Postgres; the refresh gate is one atomic `UPDATE ... RETURNING`. Do not add a Redis mirror.
- Secrets are `SecretStr` in `Settings`; a startup guard rejects defaults outside `dev`/`unittest`. New secrets need a guard entry and a README configuration row.
- Auth-protected routes use `CurrentUser` (or `OptionalUser`); do not re-implement token parsing. Do not change `src/app/modules/auth/`, `src/app/modules/users/` or `src/app/core/security.py` internals unless the task is about auth.
- Error messages must not reveal whether an account exists (see [Known issues](README.md#known-issues) for the accepted gaps).
- Validate and bound every input (`max_length`, ranges, enums). Reject unknown fields.
- Routes that send mail, check a secret or create accounts get a rate limit: `rate_limit(...)` on the route or `hit(...)` in the service before the lookup or the hash ([ADR 0013](documentation/adr/0013-rate-limiting-in-the-app-on-redis.md), [module-features.md](documentation/module-features.md#rate-limiting-a-route)). A 429 must not tell more than the normal answer would, so count submitted identifiers before any lookup.
- CORS, cookies and headers are configured centrally (`create_app()` and `src/app/core/middleware.py`); do not set them per route. A new request header that browsers send must be added to `CORS_HEADERS` in `src/app/main.py`. A route that sets or clears a cookie lists `SameSiteOnly` (from `app.core`) first in its `dependencies` ([authentication.md](documentation/authentication.md#cross-site-requests)). The client IP comes only from the ASGI scope; uvicorn's proxy headers are enabled with trusted `FORWARDED_ALLOW_IPS`.
- Do not log request bodies, query strings, `Authorization`, cookies, emails or usernames. User context in logs is `user_id` only.
- Log unexpected exceptions with `log_unexpected_error(logger, event, exc)` or `error_type=type(exc).__name__`, never `error=str(e)`: database error text can contain user data.

## Database and migrations

- SQLAlchemy 2 style only: `Mapped[...]`, `mapped_column`, `select()`; no legacy `Query`. The driver is psycopg 3.
- Models live in `src/app/modules/<name>/models.py` and subclass `Base` from `app.core`. Alembic collects them through `MODULES`. The core owns some tables itself: `idempotency_keys`, `outbox`, `inbox`, the audit tables (`audit_events`, `audit_subjects`, `audit_event_pii`, `audit_checkpoints`), the runtime tables (`runtime_flags`, `runtime_flag_overrides`, `runtime_settings`), `platform_role_assignments` and the job tracking tables (`job_runs`, `dead_letters`, `job_dispatches`, `job_pauses`); `tests/unit/core/test_model_registry.py` lists them as `CORE_TABLES`. `app_rw` cannot update or delete an audit row.
- Lock order: `idempotency_keys` → `invitations` → `email_tokens` → `login_challenges` → `users` → `sessions` → `password_credentials` → `mfa_methods` → `mfa_recovery_codes` → `platform_role_assignments` → `organizations` → `memberships` → `org_roles` → `org_role_permissions` → `org_role_changes` → `org_groups` → `org_group_members` → `org_role_assignments` → `dead_letters` → `job_dispatches` ([authentication.md](documentation/authentication.md#serialisation)).
- Row-level security: a table that holds one organization's data carries an indexed `org_id` and a policy on `app.org_id`, written by hand in its revision. A route gets the binding from `OrgMember`, a service that creates the organization or a task calls `bind_org(db, org_id)`, and crud still filters by `org_id`. `organizations`, `memberships` and `invitations` are the cross-organization index and have no policy ([database.md → Row-level security](documentation/database.md#row-level-security)).
- Avoid lazy loads in async code: use `selectinload`/`joinedload` or `await session.refresh(obj, [...])`.
- `expire_on_commit=False` is set; still re-read objects you need after a commit if another transaction may have changed them.
- Model change → autogenerate → read the generated file, fix types and names, add indexes → `uv run alembic upgrade head` locally only. Downgrade must work. Prefer expand/contract for data migrations.
- The application connects as `app_rw` (no DDL, no `TRUNCATE`, statement and idle-transaction timeouts); Alembic connects as the owner `app_owner` ([database.md → Roles](documentation/database.md#roles)). A new table needs no `GRANT`: default privileges cover it. A table the application must not change or delete rows of gets an explicit `REVOKE` in its revision. Never give the application the owner's URL.
- Each revision commits on its own (`transaction_per_migration` in `alembic/env.py`), and a lock wait gives up after 5 s (`lock_timeout` on the migration connection; a revision that changes existing tables also starts with `SET LOCAL lock_timeout = '5s'`). Take a revision's locks in the application's lock order. Validate a new CHECK on an existing table separately (`NOT VALID`, then `VALIDATE CONSTRAINT` in `autocommit_block()`), as revision `9aa625ed85af` does ([database.md](documentation/database.md#migrations)).
- New tables use the core mixins: `UUIDPrimaryKey` (UUIDv7 generated in Python), `Timestamps` (`created_at`/`updated_at`, `timestamptz`, server default `now()`) or `CreatedAt` for rows that never change. Explicit indexes for every FK and filter column. See [database.md → Model conventions](documentation/database.md#model-conventions) and [ADR 0012](documentation/adr/0012-schema-conventions-uuidv7-value-enums-usernames.md).
- Enum columns use `value_enum(MyEnum)` from `app.core`: a VARCHAR that stores the values (`login_success`) with a CHECK constraint. Never a native PostgreSQL enum. A changed value needs a migration that replaces the CHECK constraint; autogenerate does not see it.
- Constraint names come from the naming convention on `Base.metadata`. Code that reacts to a violation compares `constraint_name(exc)` with a named constant, never with a PostgreSQL default name.
- Case-insensitive uniqueness is a unique index on `lower(column)`; queries filter on the same expression. No `citext`.

## Caching and background jobs

- The core offers `@cached(ttl, key)` and `invalidate(pattern)`: a thin cashews wrapper that caches JSON return values on the one Redis client ([ADR 0003](documentation/adr/0003-caching-via-cached-decorator.md)). Cache keys include every input that changes the result, `{user_id}` included for per-user data; a missing component leaks data across users. Mutations call `invalidate(...)` in the service. TTLs come from `Settings`. There is no ETag middleware, no client cache-control middleware and no route-cache settings.
- All background work is a taskiq task in the module's `tasks.py`, declared with `@task(task_name=...)` from `app.core`, exported through `Module(tasks=...)` and subscribed to an outbox topic (`Module.topics`, `Module.subscriptions`). The service publishes the topic before its commit with `publish(db, topic, **ids)`; the relay (`python -m app.relay`) sends it to the task after the commit ([outbox.md](documentation/outbox.md), [ADR 0024](documentation/adr/0024-transactional-outbox-and-inbox.md)). A task with a side effect that must not repeat (a mail) checks `already_processed(db, context)` first and calls `record_delivery(db, context)` after it succeeded. Do not use FastAPI `BackgroundTasks`, and do not call `kiq()` from a service. Importing a module must read no settings: the broker is built by `app.worker`, `app.relay` and the API lifespan.
- Tasks receive IDs and primitives, never ORM objects, and never personal data or secrets: task arguments are stored in Redis and logged by taskiq at DEBUG. Pass the id of the row the task works on and let the task read the rest ([ADR 0010](documentation/adr/0010-token-emails-rekeyed-in-the-worker.md)).
- A task gets its database session with `db: TaskDbSession = TaskiqDepends()` (`TaskiqDepends` from `taskiq`). One session per run; the task's service owns the transaction. Do not catch database errors in a task to log their text: the `task` decorator already replaces them by `TaskDatabaseError` with types and SQLSTATE only.
- Delivery is **at least once** ([ADR 0009](documentation/adr/0009-taskiq-redis-stream-broker-and-delayed-retries.md)): a task can run twice, so every task is idempotent. While a module's kill switch is off, its tasks are skipped and their messages dropped ([runtime-config.md](documentation/runtime-config.md#kill-switches)); work that must survive a switch-off needs a periodic catch-up.
- Retries: a task with the label `retry_on_error=True` that raises `TransientTaskError` (or runs past its `timeout`) runs again after `TASKIQ_RETRY_DELAY_SECONDS`, at most `TASKIQ_RETRY_COUNT` times. Raise it only for errors that may pass (network, timeouts, a busy server). Its message must hold no personal data. Mail tasks raise `mail_delivery_error(exc) from None`. Delayed retries are schedules that the scheduler sends: a worker without a scheduler never retries (`run.py dev` starts both).
- Periodic tasks use the label `schedule=[{"cron": "0 3 * * *"}]`; times are UTC on every host, so do not set `cron_offset`. Exactly one scheduler runs, but a periodic task must still be idempotent. Batch large deletes (one transaction per batch, `FOR UPDATE SKIP LOCKED`, no user lock), as `users.cleanup` does.
- Every task gets the labels `timeout=300` and `max_age_seconds=86400` unless it sets them (`build_registry` refuses a module task with a timeout of 600 s or more). The worker records each run in `job_runs`; a message that fails for good, is delivered more than `core.task_max_deliveries` times or starts past its deadline becomes a dead letter that an admin can replay ([redis.md → Job tracking](documentation/redis.md#job-tracking), [ADR 0035](documentation/adr/0035-job-tracking-dead-letters-and-the-jobs-module.md)). A task may return a `dict[str, int]` of counts for its run record, and a cleanup task takes `dry_run: bool = False`.
- The tracking, retry and Prometheus middlewares belong to the worker (`app.worker`) only. Building the worker broker in an API process would put the API's `/metrics` into prometheus_client's multiprocess mode.

## Testing

- `tests/unit/` needs no Docker and runs in seconds. If the code under test needs no DB or Redis, it is a unit test. `tests/integration/` uses `TestClient` with Postgres and Redis Testcontainers. Do not mock the DB. Patch only external side effects: the `captured_emails` fixture replaces the mailer. ADR: [0007](documentation/adr/0007-test-split-unit-integration.md).
- Tasks run in-process in integration tests (the `app` fixture's broker is taskiq's `InMemoryBroker`), so a failing task fails the test. `run_task(client, task, *args)` runs one outside a request. Tests of the Redis transport use `redis_broker_client`. Details: [documentation/testing.md](documentation/testing.md).
- Layout: `tests/unit/{core,modules/<name>}` and `tests/integration/{core,contract,modules/<name>,admin}`. There is no backend e2e folder; frontend Playwright covers journeys.
- Do not test third-party libraries. Guard our own configuration of them.
- Each new endpoint gets: happy path, validation error, auth failure (missing, invalid, expired token), not-found or conflict, and one test proving the side effect (audit event, email, cache invalidation).
- Tests are independent: the autouse `clean_db` fixture truncates the application tables **before** each test, and pytest-randomly runs them in a new order every time (the seed is printed; `--randomly-seed=<n>` repeats an order). Use the helpers in `tests/helpers.py` (`register`, `login`, `bearer`, `Db`, `log_events`, ...); add a shared helper there instead of a copy in a test module.
- Every test must fail without the change it covers. Keep the suite deterministic (no sleeps, no real network).
- The coverage threshold is enforced by pytest-cov on the full run; do not lower it to make a PR pass.
- A new route is covered by the contract fuzzing (`tests/integration/contract/test_openapi_fuzz.py`) once it is in the OpenAPI snapshot: every status code it can answer must be documented. A pure function with a rule for every input gets a Hypothesis property test next to its example tests ([testing.md](documentation/testing.md#generated-tests)).
- CI (GitHub Actions, `.github/workflows/`) runs the definition of done on every pull request; do not change the workflows without the owner's approval.

## Definition of done

- [ ] `uv run ruff check src tests run.py alembic` and `uv run ruff format --check src tests run.py alembic` pass
- [ ] `uv run ty check` passes
- [ ] The OpenAPI snapshot test passes; after an intended contract change, regenerate `tests/unit/core/openapi_snapshot.json` with `UPDATE_OPENAPI_SNAPSHOT=1` and review the diff
- [ ] `uv run pytest` passes locally with Docker running; this full run happens once at the end and only when the user orders it (see Boundaries)
- [ ] `uv audit --frozen` and `uv lock --check` pass
- [ ] New settings added to `src/app/core/config.py`, the `.env` template and the README configuration table
- [ ] Migration generated and reviewed if models changed; command listed in the PR description
- [ ] README sections touched by the change are updated in the same PR; no TODOs without an issue reference; no new `# type: ignore` without a reason

## Git and pull requests

- Conventional Commits: `feat(auth): rotate refresh token family on reuse`, `fix(cache): ...`, `docs: ...`. One logical change per commit; keep `uv.lock` churn out of unrelated commits.
- PR description: what, why, how to verify, migration and config notes, roadmap item reference.
- Agents do not commit, push, tag or open PRs unless explicitly asked in the task.

## Boundaries

**Always:** run lint, types and the unit tests (plus the integration test files the change touched) before reporting done, then ask the user whether to run the full suite; never start the full `uv run pytest` without the user's order; keep changes minimal and local; update docs with code; ask when a decision in README → Open decisions is needed.

**Ask first:** adding or upgrading a dependency; changing `pyproject.toml` tooling config, `Dockerfile`, anything under `deployment/`; changing the middleware, security headers, CORS or cookie settings; any edit to `src/app/core/` (see "Core vs modules"); cross-module refactors; deleting files; touching `alembic/env.py`.

**Never:** apply migrations against a non-local database; run `docker stack deploy`, `docker stack rm` or anything against a Swarm manager; commit secrets or `.env.local`; disable or weaken a security check, a lint rule or a test to make something pass; log credentials, tokens or PII; use `python-jose`, `passlib`, `fastapi-cache2`, `arq`, or sync DB drivers; add business-domain features to this boilerplate; import from `app.modules` inside `app.core`.

## Do not use

`python-jose` (unpatched critical CVE), `passlib` (unmaintained, breaks on bcrypt ≥ 4.1), `fastapi-cache2` (dormant), `arq` (maintenance only), Celery for async code, `requests` in async paths (use `httpx`), `datetime.utcnow()`, `ORJSONResponse` (deprecated in FastAPI 0.131, declare a `response_model` instead).
