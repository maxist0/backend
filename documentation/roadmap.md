# Roadmap

The plan for the backend, its deployment and the admin control plane. It replaces the README roadmap (phases 0 to 7) and `admin_control_plane.md` as of 2026-12-10; [section 11](#11-where-the-old-roadmap-went) maps every old item to its new place. [Known issues](../README.md#known-issues) and [Open decisions](../README.md#open-decisions) stay in the README. Acceptance criteria are in italics.

**Status (2026-12-10):** plan only. Nothing in M0 to M3 or in track I is built yet. The readability refactor of the core and the built-in modules (README status line) finishes before M0 starts.

## Contents

1. [Target picture](#1-target-picture)
2. [Decisions of 2026-12-10](#2-decisions-of-2026-12-10)
3. [Milestones](#3-milestones)
4. [M0: Foundation](#4-m0-foundation)
5. [M1: Identity and organizations](#5-m1-identity-and-organizations)
6. [M2: Operations](#6-m2-operations)
7. [M3: Features](#7-m3-features)
8. [Track I: Infrastructure on one server](#8-track-i-infrastructure-on-one-server)
9. [Track Q: Quality, supply chain, compliance](#9-track-q-quality-supply-chain-compliance)
10. [Known issues by item](#10-known-issues-by-item)
11. [Where the old roadmap went](#11-where-the-old-roadmap-went)

## 1. Target picture

### 1.1 What a company gets

The repository ships a default set of modules that every web product needs: accounts with 2FA and passkeys, organizations, roles, legal pages and consent, notifications, file storage, support tickets, news, an AI assistant, an audit trail and an admin control plane. A company configures its legal texts, mail account, AI keys and domain, removes the modules it does not need from `MODULES`, and starts. Its own business code goes into new modules. "No business features" keeps its meaning: nothing in the repository is specific to one customer or one domain.

### 1.2 Layers and import order

| Layer | Contents | Removable |
|---|---|---|
| Core (`app.core`) | infrastructure and primitives every module uses: settings, database, errors, security, middleware, cache, rate limits, idempotency, tasks, mail transport, logging, module contract and registry, outbox, audit writer, runtime settings and flags | no |
| Platform modules | `users`, `auth`, `permissions`, `organizations`, `notification`, `storage`, `legal`, `config`, `audit`, `jobs`, `admin` | `users` and `auth` no; the others yes, with their dependants |
| Feature modules | `support`, `news`, `ai` | yes |

Imports point one way, left to right:

```
core ← users ← auth ← permissions ← organizations ← notification ← storage ← legal
     ← config ← audit ← jobs ← support ← news ← ai ← admin
```

A module imports only modules to its left. `config`, `audit` and `jobs` import nothing but the core: their primitives (flags, the audit writer, job tracking) live in the core, and the modules add the API, the search and the admin pages. `admin` imports no module at all; it reads the registry that `create_app()` builds from `MODULES` (`app.state.modules`). Cross-module reactions that would point the wrong way go through the outbox (M0.3), not through imports.

### 1.3 Module set

| Module | Responsibility | Milestone |
|---|---|---|
| `users` | profile, preferences, onboarding tracker, data export, account deletion with a 30-day grace period | built, extended in M1.4 |
| `auth` | register, login, tokens, sessions, TOTP, passkeys, API keys, step-up, ALTCHA | built, extended in M1.3 |
| `permissions` | dual-scope RBAC: platform roles and organization roles, `require_permission` | M1.1 |
| `organizations` | organizations, memberships, invitations, custom organization roles | M1.2 |
| `notification` | email, in-app bell, Web Push, digests, opt-out matrix, editable templates | M2.4 |
| `storage` | Garage (S3), presigned URLs, file metadata, virus scan, thumbnails | M3.1 |
| `legal` | versioned terms, privacy policy, imprint, cookie consent, acceptance tracking | M2.5 |
| `config` | runtime settings, feature flags, kill switches, public frontend config | M2.2 |
| `audit` | search and verification of the append-only audit trail | M2.3 |
| `jobs` | job history, dead-letter queue, cron overview, manual triggers | M2.1 |
| `admin` | the control plane: manifest, system status, logs, embedded tools, impersonation | M2.6 |
| `support` | tickets, internal notes, attachments, inbound email over IMAP | M3.2 |
| `news` | public CMS with draft and publish workflow, changelog, announcements | M3.3 |
| `ai` | assistant with streaming, RAG on pgvector, tool calling, consent, prompt versions | M3.4 |

SSO is out of scope (owner decision 2026-12-10).

### 1.4 Module contract v2

Today `Module` has `name`, `router`, `models`, `tasks` and `admin_views` ([module.py](../src/app/core/module.py)). Version 2 lets a module declare everything the platform aggregates. Registering a module in `MODULES` is the only step; nothing else is edited.

```python
@dataclass(frozen=True, slots=True)
class Module:
    name: str
    router: APIRouter
    models: ModuleType | None = None
    tasks: ModuleType | None = None
    permissions: tuple[Permission, ...] = ()          # "storage:file.read", scope platform or organization
    flags: tuple[Flag, ...] = ()                      # flags and kill switches with defaults
    audit_events: type[StrEnum] | None = None         # the event types the module writes
    notifications: tuple[NotificationType, ...] = ()  # types for the opt-out matrix
    user_data: UserDataHooks | None = None            # export(db, user_id) and erase(db, user_id)
    admin: AdminContribution | None = None


@dataclass(frozen=True, slots=True)
class AdminContribution:
    router: APIRouter | None = None                  # mounted under /api/v1/admin/<module>
    nav: tuple[AdminNavItem, ...] = ()               # sidebar entries: label key, route, icon, permission
    views: tuple[type[ModelView], ...] = ()          # sqladmin views; replaces Module.admin_views
    jobs: tuple[AdminJob, ...] = ()                  # tasks an admin may trigger, with a params model
    cache_prefixes: tuple[str, ...] = ()             # keys an admin may flush
```

What the platform does with it:

- `create_app()` mounts `admin.router` under `/api/v1/admin/<module>` behind the admin session and the permission named on each route. The `admin` module itself holds only the aggregation: the manifest, the shell routes and the cross-cutting pages ([1.5](#15-admin-control-plane)).
- The permission catalogue, the flag list, the notification types and the audit event types are the union over `MODULES`. A duplicate name stops the app at startup.
- `users` calls every `user_data.export` for the data export and every `user_data.erase`, in reverse `MODULES` order, for the account deletion.
- The frontend has one admin feature folder per module with lazy routes; the manifest tells it which modules are active and which pages the admin may see. The frontend cannot load code from the backend, so a new module with admin pages also adds its frontend folder.

### 1.5 Admin control plane

```
Browser ──WireGuard──► Traefik entrypoint "admin" (bound to the WireGuard address only)
                         ├─ admin.<domain>                SPA, same build as the public app, admin routes active
                         ├─ admin.<domain>/api/v1/admin/* API, admin session required
                         ├─ admin.<domain>/sqladmin       sqladmin  ┐
                         ├─ grafana.admin.<domain>        Grafana   │ ForwardAuth → API checks the admin session
                         ├─ prometheus.admin.<domain>     Prometheus│ and the permission for the tool
                         └─ glitchtip / status / ntfy     …         ┘
Internet ──────────────► Traefik entrypoint "websecure"
                         ├─ <domain>                      SPA, admin routes inactive
                         └─ <domain>/api/v1/*             API without /admin
```

- **One SPA, two hosts.** The same build serves both hosts. The admin route tree is lazy and activates only when the runtime config says the host is the admin host. The public host never routes `/api/v1/admin`, `/sqladmin` or any tool; the API refuses an admin token on the public host as a second line.
- **Admin session.** Login on the admin host gives an access token with its own audience (`aud=<JWT_AUDIENCE>-admin`) and a refresh cookie scoped to the admin host. 2FA is required for every account with a platform permission. Sensitive actions (impersonation, role changes, cache flush, writes in sqladmin) need a step-up: a second factor within the last 5 minutes.
- **ForwardAuth.** `GET /api/v1/admin/forward-auth` validates the admin session and the permission for the requested tool (`admin:grafana`, `admin:sqladmin`, ...). Grafana runs with its auth proxy and gets the user from a header that only Traefik sets.
- **sqladmin in an iframe.** sqladmin's own login and the shared `ADMIN_USERNAME`/`ADMIN_PASSWORD` go away; ForwardAuth replaces them. Outside `prod` every view may write. In `prod` only views marked `prod_writable` (tables for which no feature UI exists) may write. Every write goes through an sqladmin hook into the audit trail. The frame is allowed by `Content-Security-Policy: frame-ancestors https://admin.<domain>`.
- **Features and their owners.** Each page is either part of `admin` or a contribution of another module:

| Page | Owner |
|---|---|
| Dashboard: system status, containers, replicas, host load, KPIs | `admin` |
| Logs: live tail and search from Loki | `admin` |
| Runtime log levels per module, with an expiry | `admin` (primitive in the core, M0.5) |
| Modules: kill switch, targeted cache flush | `admin` (flags from M0.6, prefixes from the contracts) |
| Embedded tools: Grafana, Prometheus, sqladmin, GlitchTip, status page, links to other internal platforms | `admin` |
| Impersonation | `admin` with `auth` |
| Queues, jobs, dead letters, cron, manual triggers | `jobs` |
| Audit events: search, filters, chain verification | `audit` |
| Users, pending deletions, deleted users | `users` |
| Sessions, locks, API keys | `auth` |
| Roles and permissions | `permissions` |
| Organizations, members, invitations | `organizations` |
| Mail templates: edit, preview, test mail | `notification` |
| Runtime settings and flags | `config` |
| Legal documents and versions, consent statistics | `legal` |
| Files, quarantine | `storage` |
| Support queue | `support` |
| News editor | `news` |
| AI: system prompt versions, usage, budgets | `ai` |

### 1.6 Deployment on one server

One server, Docker Swarm with one node, Traefik v3 (owner decision 2026-12-10). Replicas protect against a crashed process and allow rolling updates without downtime. They do not protect against the loss of the server; that case is covered by backups and a documented restore (I6). High availability across servers is item I8.

| Service | Replicas | Notes |
|---|---|---|
| Traefik v3 | 1 | entrypoints `websecure` (public, HTTP/3) and `admin` (WireGuard address only) |
| frontend | 2 | static file server for the SPA build; Traefik itself serves no files |
| api | 3 | |
| worker | 2 | |
| scheduler | 1 | a singleton by design |
| outbox relay | 1 | M0.3; may run inside the scheduler service |
| migrate | one-shot | before every rollout, with an advisory lock (M0.2) |
| PostgreSQL 18 with pgvector | 1 | backups by pgBackRest to an offsite target |
| pgBouncer | 1 | transaction pooling for api and worker; migrations, the outbox relay and backups connect directly |
| Valkey "state" | 1 | `noeviction`, AOF: taskiq broker and results, rate-limit counters, pub/sub, live job state |
| Valkey "cache" | 1 | `allkeys-lru`, no persistence: `@cached` values only |
| Garage | 1 | object storage |
| ClamAV (clamd) | 1 | 3–4 GiB RAM |
| monitoring | 1 each | Prometheus, Alertmanager, Grafana, Loki, Tempo, Alloy, exporters, GlitchTip, ntfy |
| docker socket proxy | 1 | read-only, reachable only by Traefik and the admin topology reader |

The server needs about 16 GiB of RAM or more: ClamAV alone takes 3 to 4 GiB, and the monitoring stack, PostgreSQL and three API replicas follow. A measured budget is part of I3.

The split into two Valkey instances settles the README Phase 6 item "a separate Redis for the rate-limit counters": eviction can no longer reset the counters, and a full cache cannot block the broker.

## 2. Decisions of 2026-12-10

Owner decisions taken while planning. Each gets an ADR when its item starts; the numbers are indicative.

| Planned ADR | Decision | Supersedes or settles |
|---|---|---|
| 0019 | Default module set and layers ([1.2](#12-layers-and-import-order)); the core may still change during development | amends 0001 and 0008 |
| 0020 | Module contract v2 with admin contributions ([1.4](#14-module-contract-v2)) | amends 0001, supersedes 0006 |
| 0021 | Admin plane behind WireGuard, one SPA on two hosts, sqladmin in an iframe behind ForwardAuth, writes in `prod` only on an allowlist | D2 |
| 0022 | Dual-scope RBAC in the database, permissions declared by modules, none in the JWT | D3 |
| 0023 | Organizations are optional; a user can be in none, one or many; shared schema with `org_id` and row-level security as a safety net | |
| 0024 | Transactional outbox and an inbox for deduplication | |
| 0025 | Tamper-evident audit trail: pseudonymised hash chain, external checkpoints, 365-day retention | README Phase 7 audit retention |
| 0026 | One server, Swarm, Traefik v3, one PostgreSQL, two Valkey instances | D11 for now |
| 0027 | Object storage on Garage | |
| 0028 | AI module on PydanticAI with OpenAI and Anthropic | |

Other decisions of the day: no SSO; account deletion is a soft delete with a 30-day grace period, then anonymisation; feature flags are built in, no external service; support reads inbound mail over IMAP; deployment files move to their own infrastructure repository.

AGENTS.md rules that change when the items land: "Roles and permissions (D3) ... are deferred; do not build them" (M1.1), the `admin_views` field (M0.1), the 2FA stubs (M1.3), the audit table `auth_audit_log` (M0.4).

## 3. Milestones

| Milestone | Goal | Items | Needs |
|---|---|---|---|
| M0 Foundation | the primitives every module builds on | M0.1–M0.8 | readability refactor done |
| M1 Identity and organizations | who may do what, where | M1.1–M1.5 | M0 |
| M2 Operations | run and support the product | M2.1–M2.6 | M1 |
| M3 Features | storage, support, news, AI | M3.1–M3.4 | M2 (storage needs only M1) |
| Track I | one hardened server, admin plane, backups | I1–I8 | runs in parallel; I4 before M2.6 is used outside dev |
| Track Q | CI, supply chain, tests, compliance | Q1–Q5 | continuous; Q2 before the first production release |

## 4. M0: Foundation

### M0.1 Module contract v2 and registry

- [ ] ADRs 0019 and 0020.
- [ ] `Module` v2, `AdminContribution`, `AdminNavItem`, `AdminJob`, `Permission`, `Flag`, `NotificationType`, `UserDataHooks` in `app.core`; `Module.admin_views` moves to `AdminContribution.views`.
- [ ] A registry built once in `create_app()` and in the worker: the union of permissions, flags, audit event types and notification types, with a startup error on duplicates.
- [ ] `users` and `auth` move to the new fields.
- [ ] [modules.md](modules.md) shows a module with an admin contribution.
- *Adding a module with permissions, flags and an admin page changes only its own package, `MODULES` and the OpenAPI snapshot. A test proves that duplicate permission names stop the startup.*

### M0.2 Database roles and migration safety

- [ ] Three roles: `app_owner` owns the schema and runs migrations, `app_rw` is what the API and the worker use, `app_ro` for read-only tools. Default privileges so that new tables need no manual grant.
- [ ] `app_rw` has no `UPDATE`, `DELETE` or `TRUNCATE` on the audit table (M0.4).
- [ ] Alembic takes a session-level `pg_advisory_lock` on a direct connection (not through pgBouncer) before it migrates, so two `migrate` runs never overlap. The existing `lock_timeout` and the per-revision transactions stay.
- [ ] The test harness creates the same roles, so a missing grant fails a test.
- *A second migrate run started in parallel waits and then finds nothing to do. The API cannot change or delete an audit row (integration test with the `app_rw` role).*

### M0.3 Transactional outbox and inbox

The API enqueues tasks after the commit today. A crash between commit and enqueue loses the task; an enqueue that fails after the commit is logged only.

- [ ] Core table `outbox` (id, topic, payload of ids only, created_at, published_at). `publish(db, topic, payload)` writes it in the caller's transaction.
- [ ] A relay (one process, `FOR UPDATE SKIP LOCKED`, woken by `LISTEN` on a direct connection, because pgBouncer's transaction mode does not support `LISTEN`; writers may `NOTIFY` through pgBouncer; with a polling fallback) sends due rows to taskiq and marks them published. Published rows are deleted after a retention.
- [ ] Core table `inbox` (consumer, message id, processed_at). A task handler marked as a consumer records the message id in its own transaction; a second delivery finds it and does nothing.
- [ ] Every enqueue in `users` and `auth` moves to `publish`. Subscriptions between modules use topics, so a module can react to another without importing it.
- [ ] Metrics: outbox lag (oldest unpublished row), relay errors.
- *Killing the API between commit and enqueue loses no task. Delivering the same message twice runs the handler once (integration test).*

### M0.4 Tamper-evident audit trail

The audit table today is `auth_audit_log` in `auth`, kept without end, with the client IP and user agent in plain text.

- [ ] ADR 0025.
- [ ] Core table `audit_events`: id, occurred_at, chain (a period such as the day), seq, actor pseudonym, actor type (user, admin, system, api key), organization, module, event type, target type and pseudonym, request id, details (JSON without personal data), prev_hash, hash. `auth_audit_log` migrates into it.
- [ ] Rows are written only through a `SECURITY DEFINER` function that takes an advisory lock per chain, reads the previous hash and stores `hash = SHA-256(prev_hash ‖ canonical row)`. One chain per day keeps the lock contention to one day's writers and lets the retention delete whole days.
- [ ] Personal data sits in a separate table `audit_subjects` (pseudonym → user id, IP, user agent). The account deletion empties that row; the chain stays intact because it hashes only the pseudonym.
- [ ] Daily checkpoint: the head hash of each closed chain goes to the offsite backup target with object lock (D15) and into the logs. Garage cannot hold it: it implements neither Object Lock nor versioning (S3 compatibility page, checked 2026-12-10). `python -m app.cli audit verify` recomputes the chains and compares the checkpoints.
- [ ] Retention 365 days, configurable; a job deletes closed chains older than that. Decide whether IPs are stored in full or truncated (README Phase 7).
- *Changing any row or deleting one in the middle makes `audit verify` fail and name the chain. The account deletion leaves every chain valid.*

### M0.5 Logging per module at runtime

- [ ] Every module logs through `get_logger()` with the logger name `app.modules.<name>`; the core through `app.core.<area>`.
- [ ] `set_log_level(target, level, ttl)` stores the override in the state Redis and broadcasts it by pub/sub; every API and worker process applies it and reverts it when the TTL ends (maximum 1 hour). A process that starts during an override reads it on startup.
- [ ] Every change is an audit event. DEBUG output follows the same rules as INFO: no personal data, no secrets.
- *Setting `storage` to DEBUG for 10 minutes changes the level in all processes within a second and reverts it on time (integration test with two processes).*

### M0.6 Runtime settings, feature flags and kill switches

- [ ] Core tables `runtime_settings` and `flags`; values are typed by their declaration in `Module.flags`. PostgreSQL is the source of truth, each process keeps a cache and drops it on a pub/sub message.
- [ ] `flag_enabled(name, *, user=None, org=None)` with global, per-organization and per-user overrides and a percentage rollout keyed by user id.
- [ ] A kill switch `module.<name>.enabled` for every module: when off, its routes answer 503 `module_disabled` and its tasks finish without work. The core adds the check; modules write nothing for it.
- [ ] Flags marked `public` are readable by the frontend (M2.2).
- *Switching a module off takes effect in every process within a second, and switching it on again restores it without a restart.*

### M0.7 Settings from Docker secrets

- [ ] `Settings` reads `*_FILE` variables or a `secrets_dir`, so every credential can come from a Docker secret. Today `Settings` reads neither (README Phase 6).
- [ ] New secrets get a startup-guard entry: ALTCHA HMAC key, Garage keys, AI provider keys, IMAP password, Web Push VAPID key.
- *The stack file contains no credential in plain text.*

### M0.8 HTTP hardening carried over

- [ ] `Content-Security-Policy: frame-ancestors 'none'` on API responses, except the sqladmin frame. HSTS is set by Traefik (I2).
- [ ] CORS methods and headers from `Settings` instead of `*`.
- [ ] A Fetch Metadata or `Origin` check on the cookie-setting `POST /auth/*` routes (login CSRF, README Phase 1).
- [ ] Health: `GET /health/startup`, readiness answers 503 during shutdown, a graceful shutdown timeout below Swarm's `stop_grace_period`; verify whether uvicorn allows the 503 flip at all.
- [ ] A request timeout (Traefik `respondingTimeouts` in I2, plus an app-side bound for long handlers).
- *A cross-site form post to `/auth/login` gets 403.*

## 5. M1: Identity and organizations

### M1.1 `permissions`

- [ ] ADR 0022. Tables `roles` (scope `platform` or `organization`, `org_id` for custom organization roles), `role_permissions`, `platform_role_assignments`. Organization memberships carry their role (M1.2).
- [ ] Built-in roles: platform `superadmin`, `admin`, `support`; organization `owner`, `admin`, `member`. A custom organization role may hold only organization-scope permissions.
- [ ] `require_permission("support:ticket.reply")` as a route dependency, deny by default, listed before `Idempotent`. Organization routes resolve the organization from the path.
- [ ] Permission checks read a per-user permission set cached in Redis and keyed by a permission version that every role change increments. The JWT carries no permissions.
- [ ] `GET /users/me/permissions` replaces the placeholders `roles` and `permissions` in `UserResponse` (known issue 40).
- [ ] Admin contribution: roles page, assignment, audit of every change, step-up for platform roles.
- *A user without the permission gets 403 on every route that names it; a role change takes effect on the next request.*

### M1.2 `organizations`

- [ ] ADR 0023. Tables `organizations`, `memberships` (user, organization, role), `invitations`. A user can be in none, one or many organizations; signing up without one is the default.
- [ ] Organization-scoped routes live under `/orgs/{org_id}/...`. Organization tables carry `org_id` and a row-level security policy on `current_setting('app.org_id')`, which the dependency sets with `SET LOCAL` per transaction (works with pgBouncer in transaction mode).
- [ ] Invitations: frontend [task 1](../../frontend/documentation/backend-contract.md#backend-task-1-invitation-endpoints-new) (`POST /auth/invitations/lookup` and `/accept`): token only in the body, stored as SHA-256, single use, expiring, bound to the email address; an accepted invitation creates a verified user and the membership in one transaction; rate limits, no enumeration, audit events. The email link `/user/einladung?token=` comes from `Settings`.
- [ ] The last owner cannot leave or be demoted. Deleting an organization follows the same grace period as an account.
- *A query that forgets the `org_id` filter still returns only the current organization's rows (RLS test).*

### M1.3 `auth` extensions

- [ ] TOTP with recovery codes (hashed, single use); the three `/auth/2fa/*` stubs go away.
- [ ] Passkeys (WebAuthn): register, sign in, list, remove; a passkey counts as two factors.
- [ ] Step-up: tokens carry `auth_time` and `amr`; `require_recent_auth(minutes)` for sensitive routes.
- [ ] API keys for users and organizations: a visible prefix plus a secret stored as a hash, scopes as permission names, expiry, last use, revocation, own rate limits. The idempotency scope learns the API-key principal before an API-key route may be `Idempotent`.
- [ ] ALTCHA proof of work on register, forgot password, login after failed attempts and the public contact form; verified server-side with an HMAC key through the official `altcha` package (MIT). The widget's `humanInteractionSignature` is switched off, so no interaction data is collected.
- [ ] Libraries to evaluate: `webauthn` (py_webauthn) for passkeys, `pyotp` for TOTP; both maintained as of 2026-12-10.
- [ ] Impersonation tokens for the admin (M2.6) with an `act` claim (RFC 8693) naming the admin.
- *A platform account without a second factor cannot sign in on the admin host.*

### M1.4 `users` extensions

- [ ] Preferences: locale, time zone, theme; the email links use the user's locale (`/en/user/...`, README Phase 1).
- [ ] Onboarding tracker: steps declared as strings by modules, completion per user.
- [ ] Data export (GDPR Art. 15 and 20): `POST /users/me/export` collects every module's `user_data.export` into one JSON document; rate limited and audited.
- [ ] Account deletion: the request revokes all sessions and marks the account; for 30 days the user can cancel by signing in; then a job runs every module's `user_data.erase` (anonymise), deletes the idempotency rows with `scope = 'user:<id>'` (known issue 37) and empties the audit subject.
- [ ] `PATCH /users/me` can clear `display_name` (known issue 39).
- [ ] Admin contribution: user list, pending deletions with cancel and run-now, deleted (anonymised) accounts.
- *After the grace period no table holds the user's email, name or IP; the audit chains still verify.*

### M1.5 CLI

- [ ] `python -m app.cli` on the standard library's `argparse` (no new dependency until the commands outgrow it).
- [ ] `superadmin set <email>`: grants the `superadmin` role; refuses an unverified account.
- [ ] `seed`: idempotent; built-in roles, default flags, legal document drafts, mail templates; `seed --demo` adds demo users and organizations and refuses to run in `prod`.
- [ ] `audit verify` (M0.4).
- *Running `seed` twice changes nothing the second time.*

## 6. M2: Operations

### M2.1 `jobs`

- [ ] A taskiq middleware writes each run to `job_runs` (task name, status, attempts, start, end, error type; never arguments) and the live state to the state Redis. Retention 30 days.
- [ ] Dead-letter queue: taskiq-redis 1.2.4 has none and no delivery cap; its stream broker reclaims an unacknowledged message after `idle_timeout` (10 minutes) without counting. The middleware counts deliveries per message id in the state Redis and, after a maximum, moves the message to `dead_letters` and acknowledges it (known issue 21). Retry schedules get an expiry (known issues 22 and 24).
- [ ] Cron overview from the task labels; pause and resume per cron task.
- [ ] Manual trigger only for tasks listed in an `AdminJob` with a Pydantic params model; audited; step-up.
- [ ] The public `taskiq-dashboard` service is removed.
- *A task that crashes the worker on every attempt lands in the dead-letter queue after the cap and alerts.*

### M2.2 `config`

- [ ] Admin API and pages for runtime settings and flags, with history and audit.
- [ ] `GET /api/v1/config`: public flags, the active legal document versions, ALTCHA settings, the API version; cacheable for a short time.
- *A flag change appears in `/config` within the cache time.*

### M2.3 `audit`

- [ ] Search API: actor, organization, module, event type, target, time range; cursor pagination; permission `audit:event.read`.
- [ ] Chain status page: last verification, last checkpoint, failures.
- *The search never returns personal data from `audit_subjects` without the permission `audit:subject.read`.*

### M2.4 `notification`

- [ ] Channels: email, in-app, Web Push (VAPID; the frontend is a PWA). A module sends with `notify(user_id, type, data)` through the outbox.
- [ ] Opt-out matrix: user × type × channel; types marked mandatory (security, legal) cannot be switched off.
- [ ] Digests: daily or weekly bundles per user for types that allow it.
- [ ] In-app bell: list, unread count, mark read; live updates over SSE, fanned out across API replicas by pub/sub.
- [ ] Mail templates in the database, per locale, versioned, with preview and test mail. Rendering uses Jinja2's `SandboxedEnvironment` with plain data only (dicts and strings, no ORM objects), a render timeout and an output size limit, as the Jinja docs advise; the sandbox alone is "not a solution for perfect security". Jinja2 stays at 3.1.6 or later (sandbox escapes CVE-2024-56326 and CVE-2025-27516). The file templates stay as defaults for `seed`.
- *A template that tries to reach `__class__` or `__globals__` fails to render and is refused on save.*

### M2.5 `legal`

- [ ] Versioned documents per locale: terms, privacy policy, imprint, cookie policy, AI terms; draft and publish; the published version is immutable.
- [ ] Acceptance tracking: user, document version, time. A new version of a document that needs acceptance puts the account into a restricted state like `password_change_required` until it accepts (`terms_acceptance_required`).
- [ ] Cookie consent for visitors without an account: consent id, categories, policy version, time; proof of consent (GDPR Art. 7(1)); revocation as easy as consent. This settles frontend decision F7 (built in).
- [ ] In-app banner for a new version, read tracking.
- *A user who has not accepted the current terms can reach only the acceptance route, the profile and logout.*

### M2.6 `admin`

- [ ] ADR 0021. Manifest `GET /api/v1/admin/manifest`: active modules, sidebar entries filtered by the admin's permissions, tool links.
- [ ] Admin session, 2FA requirement and step-up ([1.5](#15-admin-control-plane)); `forward-auth` endpoint for the tools.
- [ ] System status: PostgreSQL (role, connections, size, slow queries), both Redis instances (memory, keys, broker backlog and pending messages), Swarm services and replicas through the read-only socket proxy, host and container load from Prometheus with a 2-second timeout that degrades to "unavailable", Traefik error rate, certificate expiry. Cached 5 seconds. Display only: scaling stays in the infrastructure scripts, because write access to the Docker API is root access to the host.
- [ ] Logs: live tail and search through the API against Loki with fixed filters (service, module, level, request id, time); audited.
- [ ] Runtime log levels (M0.5), kill switches (M0.6), cache flush limited to the prefixes a module declared, never the broker keys.
- [ ] Embedded tools: Grafana, Prometheus, sqladmin, GlitchTip, the status page, configurable links to other internal platforms.
- [ ] Impersonation: a reason is required, 30 minutes at most, read-only by default, never another platform account, a banner in the frontend, audit events for start, every write and end.
- [ ] sqladmin: ForwardAuth instead of its own login; `prod_writable` allowlist; every write audited. This settles the README Phase 1 item about the admin password hash; `token_hash` is hidden in the sessions view.
- *Every admin page is reachable only on the admin entrypoint; on the public host every admin path answers 404.*

## 7. M3: Features

### M3.1 `storage`

- [ ] ADR 0027. Garage (AGPLv3, runs as its own service) instead of MinIO: MinIO stopped publishing binaries and images in October 2025 and archived its repository in April 2026. Garage supports presigned URLs, presigned POST with `content-length-range` (enforced in its source, not documented, so a test proves it), CORS and expiration lifecycle rules; it has no Object Lock and no versioning. Single-node operation with replication factor 1 is to be confirmed.
- [ ] Garage bucket(s) with a quarantine and a clean area; table `files` (owner, organization, size, SHA-256, detected type, status `pending`, `scanning`, `clean`, `rejected`).
- [ ] Upload: `POST /files` returns a presigned upload limited in size and type; the client uploads directly; `POST /files/{id}/complete` starts the scan.
- [ ] Scan with clamd over its `INSTREAM` command (a few lines of own async code; `aioclamd` has had two releases since 2022), then strip metadata (EXIF and GPS), create thumbnails, move to clean. Infected or mismatched files are rejected and audited.
- [ ] Download through a short-lived presigned GET with `Content-Disposition`, from a separate user-content domain so that an uploaded file can never run script on the app's origin. SVG only sanitised or as attachment.
- [ ] Quotas per user and organization, orphan cleanup, `user_data` hooks. Avatars for `users` follow here.
- *An EICAR test file never reaches the clean area; a file larger than the presigned limit is refused by the storage.*

### M3.2 `support`

- [ ] Tickets with requester (user or email address), status, priority, assignee; messages; internal notes visible only with `support:note.read`; attachments through `storage`.
- [ ] Inbound mail: a job polls an IMAP mailbox (`aioimaplib` if its maintenance holds up, otherwise the standard library's `imaplib` in a thread), parses MIME with the standard library's `email` package and `policy.default`, threads replies by `In-Reply-To`/`References` and a ticket token in the reply address, stores attachments through the scan, and ignores auto-replies and bounces (`Auto-Submitted`, loop protection). Replies go out through `notification`.
- [ ] Contact form for visitors with ALTCHA.
- [ ] Mail provider for outbound SMTP and the IMAP mailbox: open decision D18.
- *A reply to a ticket mail lands in the same ticket; an auto-reply opens no ticket.*

### M3.3 `news`

- [ ] Content types: post, changelog entry, announcement (the in-app banner of an announcement uses the notification bell).
- [ ] Workflow: draft, review, scheduled, published, archived; revisions; preview links with a signed token; locales; slugs that keep German umlauts readable.
- [ ] Content as Markdown, sanitised to HTML with an allowlist; images through `storage`.
- [ ] RSS or Atom feed and sitemap entries.
- [ ] Public pages need server-rendered or regenerated HTML for search engines: the frontend's build-time prerendering (F8) does not know posts published later (open decision D13).
- *A scheduled post appears at its time without a deploy.*

### M3.4 `ai`

- [ ] ADR 0028. PydanticAI (MIT, the 2.x line is current) as the agent framework; OpenAI and Anthropic as providers, chosen per deployment in `Settings`. No LiteLLM: its PyPI releases 1.82.7, 1.82.8 (March 2026) and 1.107.0 (October 2026) were compromised, and a gateway adds nothing for two providers.
- [ ] Chat endpoint with SSE streaming; Traefik passes the stream unbuffered.
- [ ] Consent: the first use requires accepting the AI terms (`legal`); the acceptance is an audit event. The UI says that the user talks to an AI: EU AI Act Art. 50 applies since 2 August 2026, and the Digital Omnibus (Regulation (EU) 2026/1744) did not move it.
- [ ] System prompts in the database, versioned; each conversation stores the prompt version it used.
- [ ] No prompt logging: logs and metrics hold model, prompt version, token counts, duration, tool names; never content.
- [ ] RAG: table `embeddings` (pgvector 1.0, HNSW; image `pgvector/pgvector:pg18`) with `org_id` and a source reference; sources opt-in per module (news, support, files); retrieval filtered by RLS.
- [ ] Tool calling: modules declare tools; a tool runs with the caller's permissions; the loop is bounded in steps, tokens and time. No tool fetches web pages; the AI worker's outbound traffic is limited to the provider APIs.
- [ ] Budgets per user and organization; usage page in the admin.
- [ ] Whether conversations are stored, and for how long, and whether personal data is redacted (Presidio) before it reaches the provider: open decision D17.
- *A prompt that asks the model to call a tool the user has no permission for gets a refusal from the tool, not data.*

## 8. Track I: Infrastructure on one server

The deployment files move from the git-ignored `deployment/` folder into their own infrastructure repository. Until then, this section is their plan.

### I1 Infrastructure repository and provisioning

- [ ] Repository with Ansible playbooks (host setup, idempotent) and a `justfile` for daily operations: deploy, rollback, scale, logs, backup, restore test, secret rotation.
- [ ] Host hardening: SSH keys only, no root login, automatic security updates, a firewall that opens only 80, 443 (TCP and UDP) and the WireGuard port, time sync, log rotation.
- [ ] Docker daemon: no socket mounts into application containers; a read-only socket proxy for Traefik and the topology reader.
- *A fresh server reaches a running stack with one playbook run and the secrets.*

### I2 Edge: Traefik v3

- [ ] Pinned Traefik v3 (v3.8 as of 2026-12-10) on the manager node, its Swarm provider behind a read-only socket proxy; TLS 1.2 and 1.3 only; HTTP/3 (the same port open on UDP); HSTS; security headers and CSP for the SPA; compression.
- [ ] Post-quantum: Traefik negotiates the hybrid key exchange X25519MLKEM768 by default with TLS 1.3 clients through Go's defaults; setting `curvePreferences` replaces that list, so leave it unset or list X25519MLKEM768 first. Post-quantum certificates do not exist yet (Let's Encrypt plans Merkle Tree Certificates for 2027).
- [ ] ForwardAuth with `maxBodySize` and `maxResponseBodySize` set.
- [ ] Rate-limit middleware per address with an IPv6 /64 or /48 grouping; `respondingTimeouts`; access log without query strings.
- [ ] Routers: `/api` without the strip that hands the app `/v1/...` (README Phase 2); nothing public for `/docs`, `/openapi.json`, `/metrics`, `/health/ready`, `/admin`, `/sqladmin` or the taskiq dashboard (known issue 19).
- [ ] `FRONTEND_URL`, `CORS_ORIGINS` and `FORWARDED_ALLOW_IPS` set in the stack (known issue 30).
- [ ] The frontend is served by a small static server container; Traefik itself serves no files (frontend decision F6 needs this correction).
- *SSL Labs grade A+; `/metrics` from the internet answers 404.*

### I3 Application stack

- [ ] Images pinned by digest; read-only root file system with `tmpfs`; `cap_drop: ALL`; `no-new-privileges`; non-root users; resource limits; health checks; `update_config` with `start-first` and rollback; `stop_grace_period`.
- [ ] Dockerfile: `COPY --from=ghcr.io/astral-sh/uv:<pinned>`, cache mounts, `UV_COMPILE_BYTECODE=1`, digest-pinned `python:3.14-slim`, exec-form start; decide `psycopg[c]` versus `psycopg[binary]`.
- [ ] Networks: `edge` (Traefik and the public services), `backend` (API, worker, data services; `internal` where no outbound traffic is needed), `monitoring`. Outbound traffic only for SMTP, IMAP, the AI providers and the backup target.
- [ ] PostgreSQL 18 with pgvector, pgBouncer, the two Redis-compatible instances with their own configuration, Garage, ClamAV.
- [ ] pgBouncer in transaction mode: `max_prepared_statements` set (psycopg uses protocol-level prepared statements, which pgBouncer supports; SQL `PREPARE`, plain `SET`, session advisory locks and `LISTEN` do not work through it). Row-level security uses `SET LOCAL` inside the transaction, which works.
- [ ] Valkey (BSD-3, 9.2 as of 2026-12-10) for both instances instead of Redis (8.x is RSALv2, SSPLv1 or AGPLv3). Valkey states compatibility with Redis OSS 7.2 clients; the full test suite runs against Valkey before the switch, because redis-py 8, taskiq-redis and cashews are not confirmed on it.
- [ ] `migrate` as a one-shot service with a restart policy that retries a few times; the advisory lock (M0.2) makes a retry safe.
- [ ] `PROMETHEUS_MULTIPROC_DIR` on a tmpfs (known issue 20).
- [ ] Credentials only as Docker secrets; no `:-default` fallbacks; remove `DEBUG` and `REDIS_URL` from the stack.
- *Trivy finds no critical vulnerability in the images; a container cannot write outside its tmpfs.*

### I4 Admin plane over WireGuard

- [ ] WireGuard on the host, one peer per admin, keys rotated; Traefik entrypoint `admin` bound to the WireGuard address.
- [ ] Certificates for the internal host names by ACME DNS-01 (the names are not reachable for HTTP-01); this needs a DNS provider with an API (open decision D16).
- [ ] Routers for the SPA's admin host, `/api/v1/admin`, sqladmin and the tools, each behind ForwardAuth.
- *Without the VPN no admin host name resolves to a reachable service.*

### I5 Observability

- [ ] Pinned monitoring images; Prometheus scrapes by Swarm service DNS; the `api` job's `metrics_path` becomes `/metrics`; Grafana with `allow_embedding = true` and `[auth.proxy]` (`header_name = X-WEBAUTH-USER`, `whitelist` set to Traefik's address) and its admin password from a secret; cAdvisor without `privileged` where possible.
- [ ] Exporters: node, cAdvisor, PostgreSQL, Redis (both instances), Traefik, blackbox.
- [ ] Alertmanager to ntfy (through a bridge such as `ntfy-alertmanager`; ntfy has no native Alertmanager receiver) and email. Rules: error rate, p95 latency, database pool, brute force, disk, certificate expiry, backup age, dead letters, outbox lag, `rate_limit_fail_open_total`, Redis memory.
- [ ] Tracing: FastAPI's OpenTelemetry plus SQLAlchemy, psycopg, Redis and httpx instrumentation, OTLP to Alloy and Tempo, `trace_id` in log records.
- [ ] Metrics: OpenTelemetry HTTP semantic conventions; cache hit and miss, queue depth, pool usage.
- [ ] Logs: retention in Loki per GDPR policy; client IPs hashed or truncated (README Phase 3).
- [ ] GlitchTip for backend and frontend errors, with personal data scrubbed in the SDKs.
- [ ] Uptime Kuma with a status page. It has to run outside this server to see this server fail (open decision D14).
- *Every alert rule has a runbook link and fires in a test.*

### I6 Backup and disaster recovery

- [ ] pgBackRest: full and incremental backups, WAL archiving, point-in-time recovery, encrypted repository at an offsite S3 target (open decision D15), not the Garage on the same server.
- [ ] Garage data, the state Redis's AOF, the secrets and the configuration backed up offsite.
- [ ] A weekly automated restore into a scratch environment with a check query; the result is a metric and an alert.
- [ ] Runbooks: restore to a new server, rotate secrets, renew certificates, incident response. Targets: RPO 15 minutes, RTO 4 hours (to be confirmed).
- *A restore drill on a new server meets the RTO.*

### I7 Additional services

- [ ] ClamAV (1.4 LTS or 1.5): clamd with freshclam. It needs 3 GiB, preferably 4 GiB, of RAM, and a database reload briefly doubles the signatures' 1.2 GiB. This is the largest single item in the server's memory budget.
- [ ] ntfy: on the admin plane only, with access control; target of Alertmanager.
- [ ] GlitchTip 7: its own database and role on the shared PostgreSQL; Valkey is optional (without it GlitchTip queues in PostgreSQL).
- [ ] pgBackRest 2.60 (I6).
- [ ] Uptime Kuma (I5).
- [ ] ALTCHA needs no service: the backend creates and verifies challenges with an HMAC key.

### I8 Later: high availability on several servers

Starts when there are at least three servers. Then: Swarm with three managers, PostgreSQL with Patroni and etcd plus HAProxy (or Kubernetes with CloudNativePG, open decision D11), a read replica used only through an explicit `ReadDbSession` for reports and search, Redis Sentinel for the state instance, Garage across three zones, Traefik on every node.

## 9. Track Q: Quality, supply chain, compliance

### Q1 Developer tooling

- [ ] A `justfile`: install, dev, test, lint, typecheck, migrate, build.
- [ ] `pre-commit` or `prek` with ruff, mypy, gitleaks and `uv lock --check`.
- [ ] `.env` template complete for every new setting; decide whether a separate `.env.example` is still needed.

### Q2 CI and supply chain

- [ ] CI platform (D5). Gates: `uv lock --check`, ruff, mypy, pyright, pytest with coverage, `uv audit`, `alembic check`, gitleaks, semgrep, OpenAPI lint and a diff against the previous release.
- [ ] Image: build, Trivy and Grype, CycloneDX SBOM attached, cosign signature, SLSA provenance.
- [ ] Renovate for `uv.lock`, base images and CI actions (pinned by SHA).
- [ ] Conventional Commits enforced; changelog and version tags generated.

### Q3 API contract

- [ ] `ETag` and `If-Match` on mutable resources (412 on mismatch).
- [ ] Response examples in OpenAPI; CI export of the schema.

### Q4 Tests and performance

- [ ] Every module item ships with the tests of the definition of done.
- [ ] Schemathesis against the OpenAPI schema; mutation testing (mutmut) on `auth/service/` nightly.
- [ ] k6 load baseline and documented SLOs.

### Q5 Documentation and compliance

- [ ] `SECURITY.md`, `CHANGELOG.md`, `CODEOWNERS`, `CONTRIBUTING.md`, `LICENSE` (D8).
- [ ] Cyber Resilience Act and NIS2: SBOM, vulnerability handling, reporting process.
- [ ] Record of processing activities (GDPR Art. 30) for every module, including the stored idempotent responses and how long backups keep data.
- [ ] Technical and organisational measures; a data protection impact assessment for `ai` and the audit trail; a list of processors (mail provider, OpenAI, Anthropic, backup target).
- [ ] A retention table per data class (sessions, tokens, audit, logs, job runs, notifications, files, conversations, backups).

## 10. Known issues by item

| Known issue | Item |
|---|---|
| 17 locked-account timing, 23 forgot-password timing | stays open; rate limits mitigate; revisit with M1.3 |
| 19 `/health/ready` public | I2 |
| 20 shared `/tmp` metrics directory | I3 |
| 21 no dead-letter queue | M2.1 |
| 22, 24 retry schedules | M2.1 |
| 30 stack without `FRONTEND_URL`, `CORS_ORIGINS`, `FORWARDED_ALLOW_IPS` | I2 |
| 35, 36 idempotency edge cases | M0.8 (request timeout), M1.3 (API-key principal) |
| 37 idempotent responses with personal data | M1.4 |
| 38 login holds a pooled connection during Argon2 | M1.3 |
| 39 `display_name` cannot be cleared | M1.4 |
| 40 placeholder roles, permissions, preferences, 2FA stubs | M1.1, M1.3, M1.4 |
| 41 sqladmin export of the user list | M2.6 |
| 42 non-ASCII email addresses | M2.4 |

## 11. Where the old roadmap went

Done items of the old phases 0 to 7 are in the git history of the README. Open items moved here:

| Old item | New |
|---|---|
| Phase 0: `.env.example`, task runner, pre-commit | Q1 |
| Phase 1: security headers, CORS methods and headers, login CSRF, request limits | M0.8, I2 |
| Phase 1: admin panel password hash, `token_hash` hidden | M2.6 |
| Phase 1: protect `/metrics` | I2 |
| Phase 1: `SECURITY.md` | Q5 |
| Phase 1: email links with locale and invitation link | M1.4, M1.2 |
| Phase 1: forgot-password timing | known issue 23 |
| Phase 2: Traefik `/api` strip | I2 |
| Phase 2: `ETag`/`If-Match`, OpenAPI examples, lint and diff | Q3, Q2 |
| Phase 2: health 503 on shutdown, startup probe | M0.8 |
| Phase 2: invitation endpoints | M1.2 |
| Phase 3: tracing, log IPs, metrics conventions, alerting | I5 |
| Phase 3: graceful shutdown | M0.8 |
| Phase 4: `alembic check` in CI, migration checklist | Q2 |
| Phase 5: CI, Renovate, Conventional Commits, mutation testing, Schemathesis | Q2, Q4 |
| Phase 6: Dockerfile hardening, Swarm stack, credentials, routing, monitoring stack | I2, I3, I5 |
| Phase 6: separate Redis for rate-limit counters | I3 (state and cache instances) |
| Phase 6: Kubernetes manifests | I8 |
| Phase 7: changelog, licence, compliance appendix, record of processing, load test | Q4, Q5 |
| Phase 7: audit retention and personal data | M0.4, M1.4 |
| `admin_control_plane.md`: module admin metadata | M0.1 |
| `admin_control_plane.md`: `require_admin` | M1.1, M2.6 |
| `admin_control_plane.md`: bootstrap config | M2.6 manifest |
| `admin_control_plane.md`: taskiq tracking middleware | M2.1 |
| `admin_control_plane.md`: topology aggregator | M2.6 system status |
| `admin_control_plane.md`: monitoring stack alignment | I5 |
