# Roadmap

The plan for the backend, its deployment and the admin control plane. It replaces the README roadmap (phases 0 to 7) and `admin_control_plane.md` as of 2026-12-10; [section 11](#11-where-the-old-roadmap-went) maps every old item to its new place. [Known issues](../README.md#known-issues) and [Open decisions](../README.md#open-decisions) stay in the README. Acceptance criteria are in italics.

**Status (2026-12-21):** M0 is done except the items it hands on to later ones. M1.0 (MFA) is done. M1.1 (platform roles and declared permissions) is done on 2026-12-12 except what it hands on: the stored-name report moved to M1.2 slice 3 (built 2026-12-19), step-up for `sensitive` permissions to M1.3, and the admin routes are unreachable until M2.6. The permission cache is dropped (decision of 2026-12-12, see M1.2). M1.2 (`organizations`) is done on 2026-12-19 in four slices: organizations, memberships, default roles, role assignments, row-level security; invitations; custom roles with holder limits, the edit preview, the transfer and the stored-name report; groups with the explain endpoint. ADR 0023 is accepted. From M1.3 the session list and ending one session are built (2026-12-13), and the step-up for `sensitive` platform permissions (2026-12-19). From M2.6 the admin session is built on 2026-12-19 ([ADR 0021](adr/0021-admin-session-audience-and-step-up.md)): its own audience, cookie and 8-hour end, the admin sign-in with a required second factor, and `admin_access` checks the admin token instead of answering 404. The admin manifest is built on 2026-12-21 in the new module `admin` (`GET /api/v1/admin/manifest`, the first M2.6 item; the embedded tools are a module declaration, the system status, logs, ForwardAuth and impersonation are open). The new module `config` is built on 2026-12-21: the admin API for runtime log levels, kill switches, flags and settings, each change with step-up and a reason ([runtime-config.md → The admin API](runtime-config.md#the-admin-api)); the cache flush is not built, because nothing uses the cache yet. I3 now has a locally verified backend Dockerfile with pinned bases, BuildKit dependency caches and a non-root runtime; the Swarm stack and production deployment are not implemented.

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
| Platform modules | `users`, `auth`, `permissions`, `organizations`, `notification`, `storage`, `legal`, `config`, `audit`, `jobs`, `admin` | `users`, `auth`, `permissions` and `admin` no; the others yes, with their dependants |
| Feature modules | `support`, `news`, `ai` | yes |

Imports point one way, left to right:

```
core ← users ← auth ← permissions ← organizations ← notification ← storage ← legal
     ← config ← audit ← jobs ← support ← news ← ai ← admin
```

A module imports only modules to its left. `config`, `audit` and `jobs` import nothing but the core: their primitives (flags, the audit writer, job tracking) live in the core, and the modules add the API, the search and the admin pages. `admin` imports only the core and `users` (`AdminUser`); it reads the registry that `create_app()` builds from `MODULES` and the declarations of the other modules, never their code. Cross-module reactions that would point the wrong way go through the outbox (M0.3), not through imports.

### 1.3 Module set

| Module | Responsibility | Milestone |
|---|---|---|
| `users` | profile, preferences, onboarding tracker, data export, account deletion with a 30-day grace period | built, extended in M1.4 |
| `auth` | register, login, tokens, sessions, TOTP, passkeys, API keys, step-up, ALTCHA | built, extended in M1.0 and M1.3 |
| `permissions` | admin API of the platform roles, platform catalogue, sqladmin view, `superadmin` command. The role primitive and the check are core; `require_platform_permission` is in `users` ([permissions.md](permissions.md#where-the-parts-live)) | built in M1.1 |
| `organizations` | organizations, memberships, invitations, default and custom roles, several roles per member, groups, resource grants, `require_org_permission` | M1.2 (slices 1 and 2 built, [organizations.md](organizations.md)), M1.6 |
| `notification` | email, in-app bell, Web Push, digests, opt-out matrix, editable templates | M2.4 |
| `storage` | Garage (S3), presigned URLs, file metadata, virus scan, thumbnails | M3.1 |
| `legal` | versioned terms, privacy policy, imprint, cookie consent, acceptance tracking | M2.5 |
| `config` | runtime settings, feature flags, kill switches, runtime log levels, public frontend config | admin API built 2026-12-21 (M2.2, M2.6); public `GET /config` and `RUNTIME_*` environment defaults 2026-12-22 |
| `audit` | search and verification of the append-only audit trail | sqladmin views built with M0.4, API in M2.3 |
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
    nav: tuple[AdminNavItem, ...] = ()               # sidebar entries: label key (admin.<module>.<key>), route (relative to the admin base), icon, permission
    views: tuple[type[ModelView], ...] = ()          # sqladmin views; replaces Module.admin_views
    jobs: tuple[AdminJob, ...] = ()                  # tasks an admin may trigger, with a params model
    cache_prefixes: tuple[str, ...] = ()             # keys an admin may flush
```

What the platform does with it:

- `create_app()` mounts `admin.router` under `/api/v1/admin/<module>` behind the admin session and the permission named on each route. The `admin` module itself holds only the aggregation: the manifest, the shell routes and the cross-cutting pages ([1.5](#15-admin-control-plane)).
- The permission catalogue, the flag list, the notification types and the audit event types are the union over `MODULES`. A duplicate name stops the app at startup.
- `users` calls every `user_data.export` for the data export and every `user_data.erase`, in reverse `MODULES` order, for the account deletion.
- The frontend has one admin folder per module, `frontend/src/admin/modules/<module>/`, with lazy routes; the manifest tells it which modules are active and which pages the admin may see. The frontend cannot load code from the backend and routes only pages that have a folder, so a new module with admin pages also adds its frontend folder.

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
                         ├─ <domain>                      SPA, admin routes inactive, /assets/admin/ blocked (404)
                         └─ <domain>/api/v1/*             API without /admin
```

- **One SPA, two hosts.** The same build serves both hosts. Every chunk that contains admin code is written to `assets/admin/`; the service worker does not precache it, and a check after the build fails if admin code or admin texts land in another chunk. The public bundle holds only the location check and one dynamic import; the admin brings its own router instance. The admin activates on admin locations: until the admin host exists it is served under `/admin` and `/en/admin` on the public host; with the build variable `VITE_ADMIN_HOST=admin.<domain>` it covers the whole admin host and the paths drop the `/admin` prefix (`frontend/src/config/admin-location.ts`). The public host never routes `/api/v1/admin`, `/sqladmin` or any tool; the API refuses an admin token on the public host as a second line.
- **Admin session.** Login on the admin host gives an access token with its own audience (`aud=<JWT_AUDIENCE>-admin`) and a refresh cookie scoped to the admin host. 2FA is required for every account with a platform permission. Sensitive actions (impersonation, role changes, cache flush, writes in sqladmin) need a step-up: a second factor within the last 5 minutes.
- **ForwardAuth.** `GET /api/v1/admin/forward-auth` validates the admin session and the permission for the requested tool (`admin:grafana`, `admin:sqladmin`, ...). Grafana runs with its auth proxy and gets the user from a header that only Traefik sets.
- **sqladmin in an iframe.** sqladmin's own login and the shared `ADMIN_USERNAME`/`ADMIN_PASSWORD` go away; ForwardAuth replaces them. Outside `prod` every view may write. In `prod` only views marked `prod_writable` (tables for which no feature UI exists) may write. Every write goes through an sqladmin hook into the audit trail. The frame is allowed by `Content-Security-Policy: frame-ancestors https://admin.<domain>`; the same exception drops `X-Frame-Options: DENY` for those responses.
- **Features and their owners.** Each page is either part of `admin` or a contribution of another module:

| Page | Owner |
|---|---|
| Dashboard: system status, containers, replicas, host load, KPIs | `admin` |
| Logs: live tail and search from Loki | `admin` |
| Runtime log levels per module, with an expiry | `config` (primitive in the core, M0.5; owner decision 2026-12-21) |
| Modules: kill switch | `config` (flags from M0.6; owner decision 2026-12-21) |
| Flags and runtime settings | `config` (M0.6, M2.2) |
| Targeted cache flush | `admin` (prefixes from the contracts); not built, no module uses the cache yet |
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

Each long-lived environment has one dedicated server and its own one-node Docker Swarm, initially in the same VPC: one server for production and one for staging (plan agreed 2026-12-20). Each uses Traefik v3 (owner decision 2026-12-10). Replicas protect against a crashed process and allow rolling updates without downtime. They do not protect against the loss of that environment's server; that case is covered by backups and a documented restore (I6). High availability across servers within an environment is item I8.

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
| node agents and exporters | 1 each | scrape and collect this server's signals; monitoring backends run on a separate shared server (1.7) |
| docker socket proxy | 1 | read-only, reachable only by Traefik and the admin topology reader |

The production server needs about 16 GiB of RAM or more: ClamAV alone takes 3 to 4 GiB, followed by PostgreSQL and three API replicas. A measured budget is part of I3. Staging uses a smaller measured allocation. The monitoring server has its own capacity budget.

The split into two Valkey instances settles the README Phase 6 item "a separate Redis for the rate-limit counters": eviction can no longer reset the counters, and a full cache cannot block the broker.

### 1.7 Environment topology and delivery

| Environment | Placement | Data and access |
|---|---|---|
| `prod` | Dedicated, larger server and one-node Swarm in the VPC | Own database, state and cache services, volumes, secrets and deployment networks; no staging access |
| `stage` | Separate, smaller server and one-node Swarm in the same VPC | Own services, volumes and secrets; no production data or credentials; restricted to authorized testers by default; backend digest promoted to production, frontend built separately from the same source commit |
| `test` | Short-lived CI resources | No permanent stack or full monitoring deployment; use isolated test data and services |
| monitoring | Separate server in the VPC | One shared observability stack for production and staging, with environment-separated access, dashboards, retention and alert labels; scrape endpoints are private and restricted to this server |

The unmanaged VPC provides connectivity, not the environment isolation boundary: there are no provider-managed security groups. Host firewalls and separate deployment networks deny stage-to-prod traffic. Production and staging never share a database, broker/cache, object store, secrets or persistent volumes. Staging uses smaller resource allocations and retention, while production capacity is based on measured load and SLOs.

Build the backend image once and promote that immutable digest from staging to production; do not rebuild it per environment. The frontend is built separately for staging and production from the same source commit because it embeds `VITE_SITE_URL` and `VITE_ADMIN_HOST`, and the site URL affects prerendered output. Both workflows publish images only after CI succeeds and record immutable digests; deployments must use those digests, not tags. The existing GitHub Actions CI for the backend and frontend remains in place; this plan does not introduce another CI platform. External uptime monitoring remains outside this VPC (I5).

## 2. Decisions of 2026-12-10

Owner decisions taken while planning. Each gets an ADR when its item starts; the numbers are indicative.

| Planned ADR | Decision | Supersedes or settles |
|---|---|---|
| 0019 | Default module set and layers ([1.2](#12-layers-and-import-order)); the core may still change during development | amends 0001 and 0008 |
| 0020 | Module contract v2 with admin contributions ([1.4](#14-module-contract-v2)) | amends 0001, supersedes 0006 |
| 0021 | Admin plane behind WireGuard, one SPA on two hosts with the admin code isolated in `assets/admin/`, sqladmin in an iframe behind ForwardAuth, writes in `prod` only on an allowlist | D2 |
| 0022 | Dual-scope RBAC in the database, permissions declared by modules, none in the JWT; refined 2026-12-11: fixed role sets, `implies`/`own`/`sensitive`, platform roles with time ranges and 2FA, impersonation ([accepted 2026-12-12](adr/0022-permissions-platform-roles-and-declared-permissions.md), amended the same day) | D3 |
| 0023 | Organizations are optional; a user can be in none, one or many; shared schema with `org_id` and row-level security as a safety net; refined 2026-12-11: several roles per member, groups, custom roles with holder limits, resource grants with a restricted mode; built in slices, amended 2026-12-12, 2026-12-13 and 2026-12-19 ([accepted 2026-12-19](adr/0023-organizations-roles-groups-and-resource-access.md)) | |
| 0024 | Transactional outbox and an inbox for deduplication | |
| 0025 | Tamper-evident audit trail: pseudonymised hash chain, external checkpoints, 365-day retention | README Phase 7 audit retention |
| 0026 | One server, Swarm, Traefik v3, one PostgreSQL, two Valkey instances | D11 for now |
| 0027 | Object storage on Garage | |
| 0028 | AI module on PydanticAI with OpenAI and Anthropic | |
| 0029 | Runtime flags, settings and kill switches (M0.6); recorded 2026-12-11 | amends 0020 |
| 0031 | MFA: TOTP with recovery codes, a login challenge, `amr` in the token, a schema open for SMS and email (M1.0); recorded 2026-12-11 | |

Other decisions of the day: no SSO; account deletion is a soft delete with a 30-day grace period, then anonymisation; feature flags are built in, no external service; support reads inbound mail over IMAP; deployment files move to their own infrastructure repository.

AGENTS.md rules that change when the items land: "Roles and permissions (D3) ... are deferred; do not build them" (changed with M1.1), the `admin_views` field (M0.1), the 2FA stubs (M1.0), the audit table `auth_audit_log` (M0.4).

## 3. Milestones

| Milestone | Goal | Items | Needs |
|---|---|---|---|
| M0 Foundation | the primitives every module builds on | M0.1–M0.9 | readability refactor done |
| M1 Identity and organizations | who may do what, where | M1.0–M1.6 | M0 |
| M2 Operations | run and support the product | M2.1–M2.6 | M1 |
| M3 Features | storage, support, news, AI | M3.1–M3.4 | M2 (storage needs only M1) |
| Track I | one hardened server, admin plane, backups | I1–I8 | runs in parallel; I4 before M2.6 is used outside dev |
| Track Q | CI, supply chain, tests, compliance | Q1–Q5 | continuous; Q2 before the first production release |

## 4. M0: Foundation

Sharpened on 2026-12-10, before the work started. The order of work is M0.7, M0.8, M0.2, M0.1, M0.3, M0.4, M0.6, M0.5, then M0.9 alongside the items that need it. Owner decisions of that day:

- The full scope stays: every contract field, the runtime log levels and the runtime settings belong to M0.
- The outbox is built with topics, an inbox and `LISTEN`.
- The audit chain is formed by a sealer, not by a lock in the request.
- Client IPs are kept in full for 90 days.
- `/health/startup` stays, because the app will also run on Kubernetes later.
- No database outside development exists yet, and every database is set up from scratch. Until the first production deployment, a schema change carries no data migration from the current state: a replaced table is dropped with its rows, and a dev database is reset with `docker compose -f compose.dev.yaml down -v`. Revisions are still generated, reviewed and downgradable.

Where this section deviates from the first draft, the item says so.

### M0.1 Module contract v2 and registry

- [x] ADRs 0019 and 0020.
- [x] The core package `app.core.contract` replaces `core/module.py` and defines the following types, all frozen and slotted:
  - `Module` with the fields of [1.4](#14-module-contract-v2), plus `runtime_settings`, `topics` and `subscriptions` (M0.3);
  - `AdminContribution`, `AdminNavItem`, `AdminJob`;
  - `Permission`, `Flag`, `RuntimeSetting`, `NotificationType`, `UserDataHooks`, `Subscription`.
- [x] `build_registry(MODULES)` returns a `Registry`:
  - the union of every declaration;
  - the map from task name to module (task names carry no module prefix today: `auth` registers `email.*`);
  - a kill-switch flag `module.<name>.enabled` for every module except `users` and `auth`.

  A duplicate name of a module, permission, flag, setting, audit event type, topic or notification type stops the startup with `RegistryError`. So does a subscription to an undeclared topic. Audit event types are stored with the module prefix (`auth.login_success`).
- [x] `create_app()` keeps the registry in `app.state.registry`. The worker, the relay (M0.3) and the CLI (M0.9) build the same registry. `create_admin` reads the sqladmin views from it.
- [x] Module admin routers are mounted under `/api/v1/admin/<module>` behind the core dependency `admin_access`. Until M2.6 that dependency always answered 404; since 2026-12-19 it requires an admin access token (401 otherwise, [ADR 0021](adr/0021-admin-session-audience-and-step-up.md)).
- [x] `auth` moves `admin_views` to `admin=AdminContribution(views=...)`, and gets `audit_events` (M0.4) and `topics`/`subscriptions` (M0.3).
- [x] [modules.md](modules.md) shows a module with an admin contribution.
- *Adding a module with permissions, flags and an admin page changes only its own package, `MODULES` and the OpenAPI snapshot. A test proves that duplicate permission names stop the startup.*

### M0.2 Database roles, migration safety and timeouts

- [x] Three login roles:
  - `app_owner` owns the database and the schema `public` and runs the migrations;
  - `app_rw` is what the API, the worker, the relay and the CLI use;
  - `app_ro` is for read-only tools.

  Roles belong to the cluster, so Alembic does not create them. Since M0.9 `python -m app.cli db bootstrap` does, in dev, in the test harness and in production (I1 calls it); it replaced the initdb script `dev/postgres-init/`.
- [x] A migration (`4e1f5d3a3e49`) sets the owner's default privileges, so that new tables need no manual grant, and grants on the existing tables.
- [x] `app_rw` has no `UPDATE`, `DELETE` or `TRUNCATE` on `audit_events` (done with M0.4, on every audit table; `TRUNCATE` and DDL are denied on every table).
- [x] `ALTER ROLE app_rw SET statement_timeout`, `idle_in_transaction_session_timeout`. This is the app-side request bound of M0.8; an asyncio timeout middleware would cancel transactions half-way.
- [x] Alembic connects as `app_owner`, the app as `app_rw`. Since M0.9 both from `DB_HOST`, `DB_PORT`, `DB_NAME` and the role's own password (`DB_OWNER_PASSWORD`, `DB_APP_PASSWORD`) instead of one URL each.
- [x] Alembic takes a session-level `pg_advisory_lock` on its own direct connection (not through pgBouncer) before it migrates, so two `migrate` runs never overlap. The lock is taken with a longer `lock_timeout` than the 5 s that the revisions keep. The per-revision transactions stay.
- [x] The test harness creates the same roles: it migrates as the owner, and the app under test runs as `app_rw`, so a missing grant fails a test.
- *A second migrate run started in parallel waits and then finds nothing to do. The API cannot change or delete an audit row (integration test with the `app_rw` role).*

### M0.3 Transactional outbox and inbox

Before M0.3 the API enqueued tasks after the commit: a crash between commit and enqueue lost the task, and an enqueue that failed after the commit was only logged. Done on 2026-12-10; [outbox.md](outbox.md).

- [x] ADR 0024.
- [x] Core table `outbox` (id, topic, payload of ids only, created_at, published_at). `publish(db, topic, **ids)` writes it in the caller's transaction, before the commit, and sends `NOTIFY outbox`. The notification arrives on commit and also works through pgBouncer.
- [x] Modules declare the topics they publish (`Module.topics`) and their subscriptions (`Subscription(topic, task)`). A module reacts to another module's topic without importing it.
- [x] The relay is its own process, `python -m app.relay`, one replica, started by `run.py dev`. It works like this:
  - It holds a direct connection with `LISTEN outbox` (pgBouncer's transaction mode does not support `LISTEN`) and polls as a fallback.
  - It takes due rows with `FOR UPDATE SKIP LOCKED` and sends each to every subscribed task, with the message id as a label.
  - It then marks the rows published. A failure rolls the batch back, and the rows are sent again.
- [x] Core table `inbox` (consumer, message id, processed_at). A subscribed task checks `already_processed(db, context)` first and calls `record_delivery(db, context)` after it succeeded; a second delivery does nothing. Deviation: recorded after the work, not claimed before it, because taskiq's retry carries the same message id and a claim would skip it.
- [x] A cleanup job deletes published outbox rows and old inbox rows after a retention.
- [x] Every enqueue in `users` and `auth` moves to `publish`. The four mail tasks of `auth` become subscribers.
- [x] Metrics from the relay's own metrics port: the age of the oldest unpublished row, and relay errors.
- *Killing the API between commit and relay loses no task. Delivering the same message twice runs the handler once (integration test).*

### M0.4 Tamper-evident audit trail

Before M0.4 the audit table was `auth_audit_log` in `auth`, kept without end, with the client IP, the user agent and free text (including the admin user name) in plain text. Done on 2026-12-10; [audit.md](audit.md).

- [x] ADR 0025.
- [x] Core tables:

  | Table | Contents |
  |---|---|
  | `audit_events` | id, occurred_at, actor type (user, admin, system, api key), actor pseudonym, organization, module, event type, target type and reference, request id, details (JSON without personal data); the chain fields chain, seq, prev_hash, hash and sealed_at are empty until sealed |
  | `audit_subjects` | pseudonym (a random UUID, not a hash of the user id) → user id |
  | `audit_event_pii` | event id → full IP and user agent |
  | `audit_checkpoints` | chain → last seq and head hash |
- [x] Requests only insert. There is no lock in the request, so writers never wait for each other.
- [x] A sealer in the relay process calls the `SECURITY DEFINER` function `audit_seal()` every few seconds. It chains the oldest unsealed rows in sealing order: `hash = SHA-256(prev_hash ‖ canonical row)`, with the canonical row built as `jsonb` text in SQL. One chain per UTC sealing day lets the retention delete whole days.

  Deviation: the first draft took an advisory lock per chain inside the request's transaction, which would have serialised every transaction that writes an audit row. The cost of the sealer is a window of a few seconds in which a row is not yet chained. `app_rw` cannot change rows in that window either.
- [x] The account deletion deletes the subject row and the PII rows. The chain stays intact because it hashes only the pseudonym.

  Deviation: the account deletion itself comes with M1.4; M0.4 provides `forget_audit_subject(db, user_id)` and its test. It deletes the client data only of events the user caused; that of events about the user caused by someone else (a stranger's failed login) ages out.
- [x] Daily checkpoint: the head hash of each closed chain goes into `audit_checkpoints` and the logs. The offsite copy with object lock follows D15. Garage cannot hold it: it implements neither Object Lock nor versioning (S3 compatibility page, checked 2026-12-10).
- [x] `python -m app.cli audit verify` recomputes the chains in SQL (`audit_verify()`) and compares them with the checkpoints.
- [x] Retention, both configurable:
  - events: 365 days, deleting closed chains only (`audit_prune()`);
  - IP and user agent: 90 days, owner decision 2026-12-10.
- [x] `auth_audit_log` is dropped without migrating its data (development data only). The `auth` helper `audit(...)` writes through the core.

  Deviation: the helper's free-text `detail` became structured `details` plus an `actor`, because the free text held personal data (the admin's name). The admin actions record the actor type `admin` without a name until M2.6.
- [x] The 24-hour throttle of the account-locked mail read `account_locked_notice_sent` rows. It moves to the column `users.lock_notice_sent_at`.
- [x] Owner decisions of the implementation (2026-12-10), beyond the draft:
  - the sealer logs the head after every round, not only daily, so the window for an undetected rewrite is one seal interval;
  - the days are linked: the first row of a day chains to the previous day's checkpoint, and checkpoints are kept after pruning;
  - the canonical row has explicit UTC timestamps and a format tag `v1`; the functions pin `search_path` and `timezone`, and `EXECUTE` is revoked from `PUBLIC`;
  - `audit_prune` refuses fewer than 365 days, so only a migration can lower the retention;
  - the sealer verifies each day it closes (`audit_verify_failures_total`);
  - actor types `user`, `admin`, `system`, `anonymous`, `api_key`; a user target is stored as its pseudonym;
  - the sqladmin views of the audit tables belong to a new module `audit`, which M2.3 extends; the trail itself stays core, because `users` and `auth` write to it;
  - `audit_seal_at(limit, day)` does the sealer's work for any day; only the owner may call it (tests).
- *Changing any row or deleting one in the middle makes `audit verify` fail and name the chain. The account deletion leaves every chain valid.*

### M0.5 Logging per module at runtime

Done on 2026-12-11 ([logging.md](logging.md#runtime-log-levels)).

- [x] Logger names are already hierarchical (`get_logger(__name__)` gives `app.modules.auth.service.login`), so a level on `app.modules.<name>` covers the whole module. The core logs as `app.core.<area>`.
- [x] `set_log_level(target, level, ttl)` works like this:
  - It stores the override as a Redis key with that TTL, at most 1 hour. Until I3 splits Redis, the key is on the cache instance.
  - It announces the change on the control channel (M0.6).
  - Every API, worker and relay process applies the override and reverts it when the TTL ends.
  - A process that starts during an override reads it on startup.
  - `taskiq` never goes below INFO.
- [x] `python -m app.cli log-level list|set|clear`. The admin page is built in module `config` (2026-12-21, M2.6).
- [x] Every change is an audit event. DEBUG output follows the same rules as INFO: no personal data, no secrets.
- [x] Owner decisions of the implementation (2026-12-11), beyond the draft:
  - targets are `<module>`, `core` and `core.<area>` only; third-party loggers (`sqlalchemy`, `httpx`, `taskiq`) are refused, because they log parameters and payloads at DEBUG;
  - the CLI takes `--ttl 30s|10m|1h`, default 15 minutes;
  - the overrides are fields of one hash `app:log_levels`, not one key each, so a read needs no scan of the cache keyspace; each field holds `<LEVEL>:<expiry>` on the Redis server's clock instead of a field TTL (`HEXPIRE`), because that needs Redis 7.4 and Ubuntu's packaged Redis is 7.0; no minimum Redis version;
  - each process reverts on its own timer, without Redis; a failed commit of the audit event undoes the Redis write.
- *Setting `storage` to DEBUG for 10 minutes changes the level in all processes within a second and reverts it on time (integration test with two processes).* `tests/integration/core/test_control_processes.py` proves it with a second operating-system process, for `audit` with a 2-second TTL, because `storage` does not exist yet.

### M0.6 Runtime settings, feature flags and kill switches

Done on 2026-12-11 ([ADR 0029](adr/0029-runtime-flags-settings-and-kill-switches.md), [runtime-config.md](runtime-config.md)), except the frontend's read of public flags, which came with M2.2 (2026-12-22).

- [x] Core tables:
  - `runtime_flags`: global value and percentage rollout;
  - `runtime_flag_overrides`: per organization or user. The subject has no foreign key: the core does not depend on a module's table;
  - `runtime_settings`.

  Values are typed by their declaration in `Module.flags` and `Module.runtime_settings`.
- [x] PostgreSQL is the source of truth. Each process keeps a snapshot and reloads it when the control channel (Redis pub/sub) announces a change, and every 30 seconds in case a message is lost (`RUNTIME_RELOAD_SECONDS`).
- [x] `flag_enabled(name, *, user_id=None, org_id=None)` checks in this order: user override, organization override, percentage rollout (keyed by user id), global value, default. `runtime_setting(name)` returns the typed value.

  Deviation: `runtime_setting(name, kind)` takes the declared type as a second argument, so the result is typed for the type checker; a wrong type raises `TypeError`.
- [x] A kill switch `module.<name>.enabled` for every module except `users` and `auth`:
  - When it is off, the module's routes answer 503 `module_disabled`.
  - Its tasks finish without work.
  - The core adds the check; modules write nothing for it.
- [x] `python -m app.cli flag ...` and `setting ...`. Every change is an audit event. The admin API is built in module `config` (2026-12-21, M2.2).
- [x] Flags and settings marked `public` are readable by the frontend: `GET /api/v1/config` (M2.2, 2026-12-22).
- [x] Owner decisions of the implementation (2026-12-11), beyond the draft:
  - a row exists only while a value differs from the default; clearing or resetting deletes it;
  - the rollout bucket is `sha256("<flag>:<user id>") % 100`, different per flag;
  - kill switches are global only: no rollout, no overrides;
  - stored values are checked on load; a row that does not fit is ignored with an error log, an undeclared one is shown by `flag list` and `setting list`;
  - `RuntimeSetting` gains `minimum`, `maximum` and `choices`;
  - history lives in the audit trail (`core.flag_changed`, `core.flag_override_changed`, `core.setting_changed`); the module name `core` is reserved;
  - the control channel is generic, so M0.5 reuses it;
  - overrides have no foreign key; M1.4 deletes a user's overrides;
  - a switched-off module's tasks are skipped and their messages dropped, with a log line and a metric; its admin routes stay reachable.
- *Switching a module off takes effect in every process within a second, and switching it on again restores it without a restart.* An integration test proves it for the API process through Redis, and `tests/integration/core/test_control_processes.py` for a second operating-system process (with M0.5).

### M0.7 Settings from Docker secrets

- [x] `Settings` reads Docker secrets through pydantic-settings' `secrets_dir` (`/run/secrets`, used when it exists). Today `Settings` reads neither secrets nor `*_FILE` variables (README Phase 6). Environment variables still win.
- [x] Alembic reads its database variables from `/run/secrets` as well (since M0.9 `database_settings()`, the same sources as `Settings`).
- [ ] Deviation: the startup-guard entries for the ALTCHA HMAC key, the Garage keys, the AI provider keys, the IMAP password and the Web Push VAPID key come with the items that add those settings (M1.3, M2.4, M3.x).
- *The stack file contains no credential in plain text.*

### M0.8 HTTP hardening carried over

- [x] `Content-Security-Policy: frame-ancestors 'none'` on every response, plus `default-src 'none'` under `API_PREFIX`. The sqladmin frame gets its exception in M2.6. HSTS is set by Traefik (I2).
- [x] CORS methods and headers as a fixed list in the core instead of `*`. They do not differ per environment.
- [x] A Fetch Metadata and `Origin` check (`SameSiteOnly`) on the cookie-setting routes `POST /auth/login`, `/refresh`, `/logout` and `/logout-all` (login CSRF, README Phase 1). Unlike the admin panel's `FetchMetadataGuard`, it lets clients without either header pass, because they are not browsers ([authentication.md](authentication.md#cross-site-requests)).
- [x] Health:
  - `GET /health/startup` answers 503 while a migration of the image is missing; a database ahead of the image (migrated by a newer one) passes, so a rollback does not crash-loop;
  - a graceful shutdown timeout below Swarm's `stop_grace_period`, from `Settings`.

  Deviation: no readiness flip to 503 during shutdown. uvicorn closes its listener before the lifespan shutdown runs, so the flip has no window. Traefik's retry and the stop grace period cover it (I2, I3).
- [x] A request timeout: Traefik `respondingTimeouts` (I2); the app-side bound is the role's `statement_timeout` (M0.2).
- *A cross-site form post to `/auth/login` gets 403.*

### M0.9 CLI skeleton

Skeleton, `db`, `flag`, `setting` and `log-level` commands done on 2026-12-11.

- [x] `python -m app.cli` on the standard library's `argparse`, pulled forward from M1.5, because M0.4, M0.5 and M0.6 need a caller before the admin UI exists.
- [x] A package `app/cli/` with one file per group, and `--env` that sets `ENVIRONMENT` for the run like `run.py dev`.
- [x] `db bootstrap|migrate|check|setup` (owner decisions 2026-12-11, [database.md](database.md#the-db-commands)):
  - `bootstrap` replaces `dev/postgres-init/10-roles.sql`: as a superuser it creates the roles or sets their passwords, creates the database when it is missing and hands it to `app_owner`;
  - the database is configured as fields, not URLs: `DB_HOST`, `DB_PORT`, `DB_NAME`, `DB_APP_PASSWORD`, `DB_OWNER_PASSWORD`, `DB_READONLY_PASSWORD`; the role names are fixed in code, and each process gets only its own password (breaking change, replaces `DATABASE_URL` and `MIGRATION_DATABASE_URL`);
  - the superuser is never configured: `--superuser NAME` (default `postgres`), its password from `PGPASSWORD`, `~/.pgpass` or a prompt;
  - passwords go to the server as SCRAM verifiers hashed by libpq; `bootstrap` refuses the public dev passwords outside `dev` and `unittest`;
  - `check` is read only and exits with 1 on any difference, including objects in `public` that another role owns (a database migrated as the superuser before M0.2 must be recreated); `setup` is `bootstrap` plus `migrate`;
  - no confirmation prompt outside dev; every command prints its target with a masked password. Downgrades and new revisions stay with `alembic`.
- [x] `audit verify` (done with M0.4), moved to `app/cli/audit.py`.
- [x] `flag` and `setting` (M0.6, [runtime-config.md](runtime-config.md#the-cli)). Both log to stderr, so stdout carries only the results.
- [x] `log-level` (M0.5, [logging.md](logging.md#runtime-log-levels)). `superadmin set|unset` (M1.1, [permissions.md](permissions.md#the-cli)); M1.5 adds `seed` (application data such as default flags; `db bootstrap` is the cluster part).
- [ ] The Swarm `migrate` service runs `python -m app.cli db migrate` instead of `alembic upgrade head` (deploy round).

## 5. M1: Identity and organizations

Refined on 2026-12-11 with the owner ([ADR 0022](adr/0022-permissions-platform-roles-and-declared-permissions.md), [ADR 0023](adr/0023-organizations-roles-groups-and-resource-access.md)): PostgreSQL only, no authorization package or service; fixed role sets, modules add permissions but never roles; several roles per member, to users and groups; time ranges, scheduled starts, reasons and history on every assignment; resource grants with a restricted mode. The order of work is M1.0, M1.1, M1.2, M1.6, M1.3, M1.4, M1.5.

### M1.0 TOTP (pulled forward from M1.3)

Done on 2026-12-11 ([ADR 0031](adr/0031-second-factor-totp-and-login-challenge.md), [authentication.md](authentication.md#mfa)).

- [x] TOTP with recovery codes (hashed, single use); the three `/auth/2fa/*` stubs go away. pyotp 2.12.5 (MIT, maintained, no known advisory as of 2026-12-11).
- [x] Tokens carry `amr`, so a session can prove a second factor. Platform roles (M1.1) depend on it.
- [x] Owner decisions of the implementation (2026-12-11), beyond the draft:
  - a two-step sign-in: `POST /auth/login` answers a challenge (stored as a hash, 5 minutes, 5 codes, single use) and `POST /auth/login/mfa` the session;
  - the TOTP secret is AES-256-GCM encrypted under a new `TOTP_ENCRYPTION_KEY`;
  - wrong codes count towards the account lock; the password step does not reset the counter;
  - enabling TOTP signs out every other session; notice mails on enable, disable and a recovery-code sign-in; an admin action removes a user's second factors;
  - the schema and the API are open for more methods (SMS, email): `mfa_methods` has one row per user and method, the answers list `methods` and `enrollable_methods`, and the second step dispatches on `method`. Only TOTP is built;
  - after the security review of the same day: on an account with a second factor a right password no longer resets the failure counter, only a right code does; a password-only login rechecks for a second factor under the user lock before its session is written. Known issue 43 (no cumulative cap on code guesses) is open for M1.3.
  - on 2026-12-12 (ADR 0032): the code follows the URL split; the MFA setup and the account's data moved to `users` (`/users/me/mfa`, `/users/me/mfa/recovery-codes`), the login step stays in `auth` (`/auth/login/mfa`); names are `mfa` throughout; routers are packages with one file per route.
- *An account with TOTP cannot sign in without the second factor or a recovery code; a used recovery code fails the second time.* `tests/integration/modules/auth/test_login_mfa.py` proves both.

### M1.1 `permissions`

Done on 2026-12-12 ([ADR 0022](adr/0022-permissions-platform-roles-and-declared-permissions.md#amendments-2026-12-12), [permissions.md](permissions.md)).

- [x] ADR 0022 accepted. `Permission` gains `implies`, `own`, `sensitive`, `default_roles`, `default_roles_own` ([ADR 0022](adr/0022-permissions-platform-roles-and-declared-permissions.md#declaring-permissions)); [modules.md](modules.md#what-a-module-declares) and the contract docstrings follow.
- [x] Fixed role sets in the core (`app.core.contract.roles`): platform `superadmin`, `admin`, `support`; organization `owner`, `admin`, `member`, `guest`. A module cannot declare a role. `superadmin` and `owner` hold every permission of their scope.
- [x] Registry: unknown `implies` targets, cycles, cross-module or cross-scope implications, unknown or wrong-scope default roles, `own` on a platform permission all stop the startup with `RegistryError`. The closure and the role matrices are computed once.
- [x] Table `platform_role_assignments` (user, role, `valid` as `tstzrange`, granted by, grant reason, revoke columns). Several roles per user; scheduled starts; rows never deleted; audit events for grant and revoke. Deviation: the table, the resolution and the audit events are core (`app.core.permissions`), because `users` and `auth` sit left of `permissions` but need the check and the "holder keeps the second factor" rule. The events are `core.platform_role_granted` and `core.platform_role_revoked`, and the table has no foreign key to `users` (like `runtime_flag_overrides`). A past `starts_at` is clamped to now; revoking a scheduled assignment keeps its range, revoking an active one ends it at now. Free-text reasons stay in the table, never in audit details.
- [x] A platform role needs an active, verified account with a second factor, and no one assigns their own role. A holder cannot switch the second factor off: 409 `platform_role_requires_mfa` for self-removal of the last factor while a role is held, now or scheduled; an admin's MFA removal revokes all the user's platform roles with the reason `mfa_removed_by_admin`. Platform permissions count only in a session whose `amr` shows a second factor.
- [x] `require_platform_permission(...)` as a route dependency, deny by default, before `Idempotent`; `create_app()` refuses a route naming an undeclared permission or one of the other scope. Deviation: it lives in `app.modules.users`, beside `Idempotent`, because it needs `CurrentUser`. It answers `permission_denied` before `mfa_required`.
- [x] The JWT carries no permissions. Metric `authz_denied_total{permission}`.
- [x] Platform catalogue (grouped by module and resource, `implies`, `own`, `sensitive`, default roles); `UserResponse` drops the placeholders `roles` and `permissions` (known issue 40) and the frontend contract names the replacement endpoints.
- [x] CLI `superadmin set <email>` (pulled forward from M1.5): refuses an unverified account or one without a second factor. Deviation: it also has `superadmin unset <email>`.
- [x] Admin contribution: the admin API for platform role assignments with time range and reason, history, the catalogue and `GET /me`, a read-only sqladmin view and a sidebar entry. Deviation: the routes sat behind `admin_access` and answered 404 until the admin session existed; since 2026-12-19 they take the admin access token (M2.6) and the sensitive grant and revoke need a step-up (M1.3).
- [x] Dropped on 2026-12-12 (see M1.2): the per-user permission cache. Deviation: no Redis cache; platform permissions are resolved from PostgreSQL on each check (one indexed query, the closure precomputed in the registry), measured by `authz_resolve_seconds{scope}`.
- [x] Moved to M1.2 slice 3 and done there on 2026-12-19 ([organizations.md → Stored names](organizations.md#stored-names-the-registry-no-longer-knows)): stored permission names the registry no longer knows are ignored and reported at startup; a migration helper renames a permission. Deviation: platform assignments store role names, a fixed enum, so nothing stored can go stale until organization roles store permission names.
- *A user without the permission gets 403 on every route that names it; a revoked or ended role takes effect on the next request, a scheduled one at its start, without a job.*

### M1.2 `organizations`

Built in slices, each reviewed before the next (owner decision of 2026-12-12, [ADR 0023](adr/0023-organizations-roles-groups-and-resource-access.md#amendments-2026-12-12)). Slice 1 is built on 2026-12-13 ([organizations.md](organizations.md)). Slice 2 (invitations) is built on 2026-12-13 ([ADR 0023, amendments 2026-12-13](adr/0023-organizations-roles-groups-and-resource-access.md#amendments-2026-12-13)). Slices 3 (custom roles) and 4 (groups) are built on 2026-12-19, back to back without a review between them (owner decision of 2026-12-19; [ADR 0023, amendments 2026-12-19](adr/0023-organizations-roles-groups-and-resource-access.md#amendments-2026-12-19); revisions `003b23b151c8` and `a279fa6b3df4`).

- [x] ADR 0023 accepted (with the last slice, 2026-12-19).
- [x] Slice 1: tables `organizations` and `memberships` (with `valid`). A user can be in none, one or many organizations; signing up without one is the default.
- [x] Slice 2: table `invitations` (revision `8f79f00593bc`, [database.md](database.md#schema-organizations-module-organizations)). Deviation: no row-level security (an index table like `memberships`), and `app_rw` keeps `DELETE` because the cleanup deletes old rows.
- [x] Slice 1: organization-scoped routes live under `/orgs/{org_id}/...`. Row-level security applies to the tables inside one organization (`org_roles`, `org_role_assignments` now; the tables of later modules when they hold an organization's data) on `current_setting('app.org_id')`, set with `set_config(..., true)` per transaction (works with pgBouncer in transaction mode) by `bind_org`, which the session re-applies in every transaction. `organizations` and `memberships` have no policy: they are the index for lookups across organizations, and every query on them filters by the user. A non-member gets 404, a member without the permission 403.
- [x] Slice 1: four immutable default rows per organization in `org_roles`, created with it.
- [x] Slice 3: custom roles (`org_role_permissions` holds only ticked permissions), `max_holders`, soft delete; `org_role_changes` for every edit ([organizations.md → Custom roles](organizations.md#custom-roles)). Routes `POST /orgs/{org_id}/roles`, `PATCH` and `DELETE /orgs/{org_id}/roles/{role_id}`; the permission `organizations:role.manage` (`admin`, sensitive). Deviations: role names are unique regardless of case together with the default rows' names (`role_name_taken`); `org_role_changes` has an `action` column; deleting takes no reason (a `DELETE` has no body); the history is listed by `GET /orgs/{org_id}/roles/{role_id}/changes`, and `RoleResponse` adds the ticked names (`ticked_permissions`) so a client edits those and not the closure. Owner decision of 2026-12-19: a caller who is not an owner edits no role they hold, directly or through a group (`own_role_edit`).
- [x] Slice 1: `org_role_assignments` to users, with `valid`, reasons and revoke columns; several roles per member; effective permissions are the closure of the union.
- [x] Slice 4: assignments to groups: `POST /orgs/{org_id}/role-assignments` takes `group_id` instead of `user_id`; `RoleAssignmentResponse` shows `principal_type`, `user_id` or `group_id`. A member holds the roles of their active groups; `MemberResponse.roles` and `members/me/permissions` show the effective roles and add `groups`. Owner decision of 2026-12-19: the `owner` role never goes to a group (`owner_not_assignable_to_group`). Deviation: assigning or revoking a role of a group the caller is an active *or scheduled* member of counts as their own change.
- [x] Slice 4: groups: `org_groups`, `org_group_members` (with `valid`), routes for groups and their members, the permissions `organizations:group.read` (`admin`, `member`) and `organizations:group.manage` (`admin`, sensitive) ([organizations.md → Groups](organizations.md#groups)). Deleting a group ends its members and revokes its roles in one transaction; ending a membership ends the user's groups.
- [x] Slice 1: rules: no escalation beyond the caller's own permissions (owners exempt), no change of one's own assignments, only owners grant the owner role, at least one open-ended owner assignment to a user, no overlap of one role for one user, a past start clamped to now, a membership end revokes the member's assignments.
- [ ] Step-up for `sensitive` permissions comes with M1.3. The platform side is built (2026-12-19, admin routes only); `require_org_permission` has no step-up yet, and the step-up route is admin-only.
- [x] Slice 3: holder limit over overlapping ranges under a row lock (also when an invitation is accepted), roles with a limit not assignable to groups (slice 4), transfer endpoint (now or scheduled) ([organizations.md → Transferring a role](organizations.md#transferring-a-role)). Owner decision of 2026-12-19: the holder hands over their own role without `role.assign`; anyone else needs it and the assigning rules. Deviations: the receiver keeps the role until the giver's assignment would have ended; a scheduled transfer of the only owner is refused (`last_owner`); `max_holders` cannot go below the active and scheduled holders.
- [x] Slice 1: `require_org_permission(...)` and `OrgMember`, deny by default, before `Idempotent`; `create_app()` refuses an undeclared or wrong-scope permission.
- [x] Decision (owner, 2026-12-12): no permission cache. Platform and organization permissions are resolved from PostgreSQL on each check (one indexed query for the roles), the result is reused for the whole request (FastAPI's per-request dependency cache), and the time is measured by `authz_resolve_seconds{scope}`. This drops the versioned cache of [ADR 0022](adr/0022-permissions-platform-roles-and-declared-permissions.md#amendments-2026-12-12) and [ADR 0023](adr/0023-organizations-roles-groups-and-resource-access.md#amendments-2026-12-12) from the roadmap. Reasons: always correct in the same transaction, exact time boundaries, no invalidation path that could leave a revoked permission alive, no Redis special case; the cost is one indexed query per protected request. A cache is introduced only when the metric shows a need ([README known issue 44](../README.md#known-issues)).
- [x] Slice 3: stored permission names the registry no longer know are ignored and reported at startup; a migration helper renames a permission in stored roles (moved here from M1.1: organization roles are the first to store permission names). Built as the router lifespan of `organizations` reading through the `SECURITY DEFINER` function `org_role_permission_names()` (row-level security hides the names from `app_rw`; no core change), and `crud.rename_permission_statements(old, new)` for Alembic revisions ([organizations.md](organizations.md#stored-names-the-registry-no-longer-knows)).
- [x] Slice 1: endpoints: catalogue for the role matrix (`GET /orgs/{org_id}/permissions/catalogue`), `GET /orgs/{org_id}/members/me/permissions`, members, roles and role assignments ([routes](organizations.md#routes)). Slice 3: preview of a role edit (`POST /orgs/{org_id}/roles/{role_id}/preview`, paged over the holders, no idempotency key). Slice 4: explain (`GET /orgs/{org_id}/members/{user_id}/permissions/explain`).
- [x] Slice 2: invitations ([organizations.md → Invitations](organizations.md#invitations), [ADR 0023, amendments 2026-12-13](adr/0023-organizations-roles-groups-and-resource-access.md#amendments-2026-12-13); built 2026-12-13): `POST /api/v1/invitations/lookup` and `/accept` in the `organizations` module (not `/auth/invitations/*`: `auth` sits left of `organizations`, and the code follows the URL, [ADR 0032](adr/0032-code-follows-the-url-split.md)). Token only in the body, stored as SHA-256 and created in the worker per mail, expiring (`organizations.invitation_days`, default 7), bound to the email address, single use; rate limits, no enumeration, audit events. The email link `/user/einladung?token=` comes from `FRONTEND_INVITATION_PATH`. Deviations from this plan and from frontend [task 1](../../frontend/documentation/backend-contract.md#backend-task-1-invitation-endpoints-new): an invitation creates no account and no session (the person signs in or registers through `auth`, then accepts; accepting by token verifies a matching address); an in-app path was added (`GET /invitations`, accept and decline by id, verified address only); old invitations are deleted 30 days after they ended or expired (GDPR). The frontend page still follows the old contract ([README known issue 45](../README.md#known-issues)).
- [x] Slice 2: the permission `organizations:member.invite` (held by `admin`), the runtime settings `organizations.invitation_days` and `organizations.open_invitations_max`, the outbox topic `organizations.invitation_created` with the mail task, and the daily task `organizations.cleanup_invitations`.
- [x] Slice 2: removing a member follows no escalation: only an owner removes an owner, and otherwise the target's permissions must be a subset of the caller's (403 `member_exceeds_own_permissions`). Guests keep 403 on the catalogue and the member list.
- [x] Slices 3 and 4: bounds on custom roles and groups per organization as runtime settings (`organizations.custom_roles_max`, default 50; `organizations.groups_max`, default 100). The bound on grants comes with M1.6. Deleting an organization moved to [M1.4](#m14-users-extensions) (owner decision of 2026-12-12).
- *A query that forgets the `org_id` filter still returns only the current organization's rows (RLS test). A user with `photos:photo.upload` in organization 1 gets 403 for it in organization 2. The last open-ended owner assignment cannot be revoked.*

### M1.6 Resource access

- [ ] `Module.resource_types` (`ResourceType` with parent and levels), validated by the registry.
- [ ] Table `resource_grants` (to users, groups or roles, with level, `valid`, reasons, revoke columns); the resource-table convention: `org_id`, ancestor ids, owner column, `restricted`.
- [ ] `authorize(...)` for one object and `visible_to(stmt, ...)` for lists, both following the four-branch rule of [ADR 0023](adr/0023-organizations-roles-groups-and-resource-access.md#resource-access); the `own` variants checked against the owner column.
- [ ] A registry test proves that every module with resource types revokes grants when it deletes a resource.
- [ ] A test module (photos and albums) under `tests/` exercises it; [database.md](database.md) documents the convention.
- *A restricted album shared with group B is listed for B's members and for owners, and for nobody else, in one query; a member with `photo.delete.own` deletes their own photo and gets 403 on another's.*

### M1.3 `auth` extensions

- [x] Session management, built on 2026-12-13 in the module `users` (the code follows the URL, [ADR 0032](adr/0032-code-follows-the-url-split.md)): `GET /users/me/sessions` lists the live sessions (one per login family, paged, `current` from `sid`) and `DELETE /users/me/sessions/{session_id}` ends one without a password (404 `session_not_found` otherwise, audited, 30 per 15 minutes per user). Signing out everywhere stays `POST /auth/logout-all` ([authentication.md](authentication.md#managing-sessions)).
- [ ] Passkeys (WebAuthn): register, sign in, list, remove; a passkey counts as two factors.
- [x] Step-up, built on 2026-12-19 with the admin session ([ADR 0021](adr/0021-admin-session-audience-and-step-up.md)): every access token carries `auth_time` and `amr`; `sessions.auth_time` is copied on rotation; `require_platform_permission` answers 403 `step_up_required` for a `sensitive` permission without a second factor of the last `STEP_UP_MAX_AGE_MINUTES`; `POST /admin/auth/step-up` renews it ([authentication.md → Step-up](authentication.md#step-up)). Deviation: no separate `require_recent_auth(minutes)`: the step-up follows the `sensitive` flag of the permission, and only on admin routes so far; the organization permissions get it later.
- [ ] API keys for users and organizations: a visible prefix plus a secret stored as a hash, scopes as permission names, expiry, last use, revocation, own rate limits. The idempotency scope learns the API-key principal before an API-key route may be `Idempotent`.
- [ ] ALTCHA proof of work on register, forgot password, login after failed attempts and the public contact form; verified server-side with an HMAC key through the official `altcha` package (MIT). The widget's `humanInteractionSignature` is switched off, so no interaction data is collected.
- [ ] Libraries to evaluate: `webauthn` (py_webauthn) for passkeys; maintained as of 2026-12-10.
- [ ] Impersonation tokens for the admin (M2.6) with an `act` claim (RFC 8693) naming the admin ([ADR 0022](adr/0022-permissions-platform-roles-and-declared-permissions.md#impersonation-built-with-m13-and-m26)): `superadmin` and `admin` read-write, `support` read-only (only `GET` and `HEAD`); never a target holding a platform role; reason and step-up required; short-lived; every request audited; no notification to the user; password, email, second factor, API keys, deletion and role changes refused.
- *A platform account without a second factor cannot sign in on the admin host.*

### M1.4 `users` extensions

- [ ] Preferences: locale, time zone, theme; the email links use the user's locale (`/en/user/...`, README Phase 1).
- [ ] Onboarding tracker: steps declared as strings by modules, completion per user.
- [ ] Data export (GDPR Art. 15 and 20): `POST /users/me/export` collects every module's `user_data.export` into one JSON document; rate limited and audited.
- [ ] Organization deletion (moved here from M1.2 on 2026-12-12): follows the same grace period as an account: the request marks the organization, members can still cancel, then a job removes it with its memberships, roles and assignments and its flag overrides (`runtime_flag_overrides`, `subject_type = 'org'`). `app_rw` has no `DELETE` on `memberships` and `org_role_assignments` (they are history), so M1.4 must decide how the removal reaches them.
- [ ] Account deletion: the request revokes all sessions and marks the account; for 30 days the user can cancel by signing in; then a job runs every module's `user_data.erase` (anonymise), deletes the idempotency rows with `scope = 'user:<id>'` (known issue 37) and the user's flag overrides (`runtime_flag_overrides`, `subject_type = 'user'`; no foreign key, M0.6) and empties the audit subject.
- [ ] `PATCH /users/me` can clear `display_name` (known issue 39).
- [ ] Admin contribution: user list, pending deletions with cancel and run-now, deleted (anonymised) accounts. Partly built on 2026-12-19: the users admin API with the list (search and filters), the detail, the sessions and the actions (lock, unlock, deactivate, reactivate, force a password change, verify the address, a reset mail, remove MFA, end sessions), the permissions `users:user.read` and `users:user.manage` (sensitive) and the guard rules for platform accounts ([authentication.md → Admin user management](authentication.md#admin-user-management)). Pending deletions and deleted accounts wait for the account deletion above.
- *After the grace period no table holds the user's email, name or IP; the audit chains still verify.*

### M1.5 CLI

- [ ] `python -m app.cli` exists since M0.9 (`argparse`, no new dependency until the commands outgrow it); M1.5 adds the commands below.
- `superadmin set <email>` moved to M1.1 and is built ([permissions.md](permissions.md#the-cli)). Built-in roles need no seed: they are code, and an organization's default role rows are created with it.
- [ ] `seed`: idempotent; default flags, legal document drafts, mail templates; `seed --demo` adds demo users and organizations and refuses to run in `prod`.
- *Running `seed` twice changes nothing the second time.*

## 6. M2: Operations

### M2.1 `jobs`

Stays on taskiq; a switch to another Redis library or a PostgreSQL queue was weighed and rejected on 2026-12-22 ([ADR 0035](adr/0035-job-tracking-dead-letters-and-the-jobs-module.md)). The mechanism is core (`app.core.jobs`, core tables `job_runs`, `dead_letters`, `job_dispatches`, `job_pauses`); the admin API and pages are the module `jobs`, registered after `config`. Owner decisions of 2026-12-22: every final failure is a dead letter; dead letters are kept 90 days, open or resolved; `support` reads, only `admin` changes, with step-up and a reason; every change is audited; one page per view as sidebar entries, no tabs; polling, no server push.

Core (built 2026-12-22; as-built notes in [ADR 0035 → Amendment 2026-12-22](adr/0035-job-tracking-dead-letters-and-the-jobs-module.md#amendment-2026-12-22-as-built), mechanism in [redis.md → Job tracking](redis.md#job-tracking)):

- [x] A worker-only middleware writes each run to `job_runs` (task id, task name, module, status, attempt, delivery, outbox message id, request id, worker, start, end, duration, error type, optional summary; never arguments or error messages), in its own session. Retention `core.job_run_retention_days` (30).
- [x] Dead-letter queue (known issue 21, closed): deliveries counted per task id in the state Redis; a message goes to `dead_letters` and is acknowledged on `failed` (non-transient), `retries_exhausted`, `delivery_cap` (`core.task_max_deliveries`, 5) or `expired`. Arguments kept for the replay (ids only). Retention `core.dead_letter_retention_days` (90). The `task()` wrapper skips a capped or expired run through a context variable; taskiq 0.13 runs `pre_execute`, the task and `post_execute` in one coroutine, as checked.
- [x] Dispatch for replay, run now and manual starts: through the table `job_dispatches`, which the relay sends, not through an outbox topic (the registry builds subscriptions only from module topics); a replay keeps the original outbox message id (inbox deduplication).
- [x] Deadlines: the relay sets a deadline from the task label `max_age_seconds` (default one day); retry schedule keys expire a day past it (known issue 24, closed).
- [x] Overdue retries are stored again under a new id on every scheduler update (subclass of `ListRedisScheduleSource`, known issue 22, closed; the cause was taskiq's scheduler loop, which does not send a schedule id twice).
- [x] Default timeout per task (300 s) through taskiq's `timeout` label, counted as a transient error; `build_registry` refuses a module task with one at or above the redelivery idle time.
- [x] Presence of every worker process and of the scheduler in the state Redis; a second scheduler shows as a warning.
- [x] Pauses per cron task in `job_pauses`, optionally until a time, applied through the control channel kind `jobs_pauses`; a paused run is recorded as `skipped_paused`; the module cron `jobs.end_expired_pauses` ends expired pauses.
- [x] `request_id` column on the outbox, set by `publish`, carried into the task's log context and `job_runs`.
- [x] Task summaries: a task may return `dict[str, int]`, stored in `job_runs.summary`; the cleanup tasks take `dry_run`.
- [x] Contract: `AdminNavItem.badge` (a module admin route answering `{count, tone}`, polled by the shell every 60 s); `AdminJob` is read by `jobs`.
- [x] Metrics `tasks_dead_lettered_total{task_name,reason}` (worker) and `job_dispatches_sent_total` (relay).

Module `jobs` (`/api/v1/admin/jobs`; permissions `jobs:job.read` for `admin` and `support`, `jobs:job.manage` for `admin`, sensitive, with a reason; built 2026-12-22):

- [x] Overview: stream length, in flight and oldest idle, waiting retries and the next one, outbox lag, open dead letters, failure rate 24 h, throughput per hour, workers and scheduler. Without the broker's Redis it answers 200 with `state_available: false` and shows the PostgreSQL parts.
- [x] Runs: cursor pages with filters (task, status, time); the attempts of one task id as a timeline with request id.
- [x] Dead letters: detail, replay, bulk replay per task (at most 100 per call), discard; badge with the open count.
- [x] Schedules from the task labels: cron expression, next three runs (`pycron`), last run; pause, resume, run now. `jobs.end_expired_pauses` cannot be paused (`pausable: false`).
- [x] Manual starts of the declared `AdminJob`s with the JSON schema of the params model (no built-in module declares one yet).
- [x] Task catalogue: module, labels, subscribed topics, kill switch, runs, failure rate, p50 and p95 duration, last success and failure (24 h, 7 days).
- [x] Audit events: `jobs.dead_letter_replayed`, `jobs.dead_letter_discarded`, `jobs.schedule_paused`, `jobs.schedule_resumed` (an automatic end with the system as actor), `jobs.schedule_run_requested`, `jobs.job_started`.
- [ ] Frontend: pages `/admin/jobs` (overview), `/runs`, `/dead-letters`, `/schedules`, `/manual`, `/tasks` as sidebar entries under "Jobs" in the operations area; shared data table, status badges, drawer, toast per action, step-up and reason dialog; polling (overview 5 s, tables 15 s, only while visible). The pages and the sidebar badge are built; the check in the browser against the running backend, in light and dark, is still to do.
- [x] Not offered: purging the stream, editing arguments, starting tasks that are neither an `AdminJob` nor a cron task, priorities or several queues.
- [x] The public `taskiq-dashboard` service and its volume are removed from the Swarm stack (owner approval 2026-12-22; `deployment/` is git-ignored, so the change is not in this repository's history).
- *A task that crashes the worker on every attempt lands in the dead-letter queue after the cap, shows on the badge and can be replayed; every replay, discard, pause and start appears in the audit trail.*

### M2.2 `config`

- [x] Admin API for runtime settings, flags with their overrides, kill switches and runtime log levels, built on 2026-12-21 in the new module `config` ([runtime-config.md → The admin API](runtime-config.md#the-admin-api), [ADR 0029 → Amendment](adr/0029-runtime-flags-settings-and-kill-switches.md#amendment-2026-12-21-the-admin-api-in-module-config-reasons)). Permissions `config:runtime.read` (`admin`, `support`) and `config:runtime.manage` (`admin`, sensitive: step-up). Owner decisions of 2026-12-21: every change needs a step-up and a reason (category in the hashed `details`, free text in `audit_event_pii.reason`, purged with the client data; [audit.md → Reasons](audit.md#reasons)). The history is the audit trail (`core.flag_changed`, ...). The admin pages follow in the frontend.
- [x] `GET /api/v1/config` (2026-12-22): the API version, the public flags (global value) and the public settings, among them `config.frontend_analytics_enabled` and `config.frontend_log_level` ([runtime-config.md → The public configuration](runtime-config.md#the-public-configuration)). Not cached: the central `Cache-Control: no-store` stays, because headers are not set per route; a short cache time needs an owner decision.
- [ ] The active legal document versions and the ALTCHA settings in `GET /config`: added as public settings by their modules when those are built.
- [x] Owner decisions of 2026-12-22 ([ADR 0029 → Amendment 2026-12-22](adr/0029-runtime-flags-settings-and-kill-switches.md#amendment-2026-12-22-environment-defaults-settings-moved-from-the-environment-public-configuration)): precedence code default < `RUNTIME_*` variable < admin panel; the login lockout, the user token and session lifetimes, the MFA challenge and the cleanup windows moved from `Settings` to runtime settings; reason categories `incident_resolved` and `support`; `audit` without kill switch.
- *A flag change appears in `/config` within the cache time.*

### M2.3 `audit`

Backend done on 2026-12-20 ([audit.md → The admin API](audit.md#the-admin-api), [ADR 0034](adr/0034-entity-references-and-audit-search.md)); the admin pages follow in the frontend.

- [x] Search API: actor, organization, module, event type, target, time range, plus actor type, outcome and request id; cursor pagination in both directions with a count capped at 10,000; a histogram for the timeline; permission `audit:event.read`.
- [x] Chain status page: the open chain and the sealer's backlog, the last verification, the status of each day; verification on demand (`audit:chain.verify`).
- [x] Owner decisions of 2026-12-20, beyond the draft:
  - no stored verification table: every verification (the sealer's for each closed day, an admin's on demand) is an audit event `core.chain_verified` inside the chain, because a table in the same database proves nothing against someone who can rewrite it; the trust anchor stays the offsite copy of the heads (D15);
  - references to other modules' objects through the module contract: `EntityKind` with a batched label resolver, `AuditRef` for `details` keys, `audit_failures` for the outcome filter; the registry checks them;
  - client data (IP, user agent) needs `audit:pii.read`, a sensitive permission with step-up;
  - `organizations:organization.read` (platform scope) gates the organization names; roles and groups of organizations show ids only, because row-level security keeps a batch across organizations from reading them.
- [x] Additions of 2026-12-20 ([ADR 0034 → Amendment](adr/0034-entity-references-and-audit-search.md#amendment-2026-12-20-seal-events-audited-client-data-reads-the-sealed-filter)):
  - the sealer records every closed day as `core.chain_sealed` (one per day, not per round), which the next day's chain seals;
  - reading client data is audited as `audit.client_data_read`;
  - the search and the histogram filter by `sealed`;
  - for the admin pages: an organization lookup (`GET /admin/organizations`, [organizations.md](organizations.md#the-admin-lookup)) and one platform role assignment by id (`GET /admin/permissions/assignments/{assignment_id}`).
- *The search never returns personal data from `audit_subjects` without the permission `audit:subject.read`.* `tests/integration/modules/audit/test_admin_events.py` proves it: without it, actors and targets are pseudonyms without id or name.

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

- [x] Manifest `GET /api/v1/admin/manifest`, built on 2026-12-21 in the new module `admin`: `{modules, nav, tools}` with the active modules, the sidebar entries filtered by the admin's permissions and the tool links ([ADR 0021 → Amendment 2026-12-21](adr/0021-admin-session-audience-and-step-up.md#amendment-2026-12-21-manifest)). The module declares `admin:dashboard.read` and `admin:tool.read` ([permissions.md](permissions.md#the-admin-module)). The frontend lists only what the manifest names. Modules that are not built yet contribute nothing, so their placeholder pages no longer show in the panel.
- [x] Admin session, 2FA requirement and step-up ([1.5](#15-admin-control-plane)), built on 2026-12-19 in path mode (`/api/v1/admin/*` on the public host) with `AdminContribution.sign_in_router`, `AdminUser`, `AdminIdempotent` and `GET /admin/users/me` ([authentication.md → Admin session](authentication.md#admin-session)). Idle timeout of 10 minutes added the same day (owner decision, ADR 0021 amendment). Deviation: the cookie is host-only on the public host until the admin host exists.
- [ ] `forward-auth` endpoint for the tools; the admin host (Track I).
- [ ] System status: PostgreSQL (role, connections, size, slow queries), both Redis instances (memory, keys, broker backlog and pending messages), Swarm services and replicas through the read-only socket proxy, host and container load from Prometheus with a 2-second timeout that degrades to "unavailable", Traefik error rate, certificate expiry. Cached 5 seconds. Display only: scaling stays in the infrastructure scripts, because write access to the Docker API is root access to the host.
- [ ] Logs: live tail and search through the API against Loki with fixed filters (service, module, level, request id, time); audited.
- [x] Runtime log levels (M0.5) and kill switches (M0.6): built on 2026-12-21 in module `config`, not `admin` (owner decision), see M2.2.
- [ ] Cache flush limited to the prefixes a module declared, never the broker keys. Open with no user yet: no module uses `@cached` or declares `AdminContribution.cache_prefixes`.
- [ ] Embedded tools: Grafana, Prometheus, sqladmin, GlitchTip, the status page, configurable links to other internal platforms. The mechanism is built (2026-12-21): `TOOLS` in `src/app/modules/admin/admin.py` (code, not a setting) feeds `manifest.tools`, and the frontend embeds each tool in an iframe. Open: the entries themselves and ForwardAuth (the item below).
- [ ] Impersonation: a reason is required (`AuditReason` from the core, built 2026-12-21), 30 minutes at most, read-only by default, never another platform account, a banner in the frontend, audit events for start, every write and end.
- [ ] sqladmin: ForwardAuth instead of its own login; `prod_writable` allowlist; every write audited. This settles the README Phase 1 item about the admin password hash; `token_hash` is hidden in the sessions view.
- *Every admin page is reachable only on the admin entrypoint; on the public host every admin path answers 404, `/assets/admin/**` included.*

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

The deployment files move from the git-ignored `deployment/` folder into the `infra` repository. Until then, this section is their plan.

### I1 Infrastructure repository and provisioning

- [ ] `infra` repository with Ansible playbooks (host setup, idempotent), separate non-secret inventory/configuration for production and staging, and a `justfile` for daily operations: deploy, rollback, scale, logs, backup, restore test, secret rotation.
- [ ] Provision one dedicated server per long-lived environment in the same unmanaged VPC; reach hosts directly over SSH and enforce stage-to-prod isolation with host firewalls and deployment networks (there are no provider-managed security groups).
- [ ] Host hardening: SSH keys only, no root login, automatic security updates, a firewall that opens only 80 and 443 (TCP and UDP) and the WireGuard port publicly, plus narrowly allow-listed private VPC paths for management and monitoring; time sync and log rotation.
- [ ] Docker daemon: no socket mounts into application containers; a read-only socket proxy for Traefik and the topology reader.
- *A fresh production or staging server reaches its own running stack with one playbook run and that environment's secrets.*

### I2 Edge: Traefik v3

- [ ] Pinned Traefik v3 (v3.8 as of 2026-12-10) on the manager node, its Swarm provider behind a read-only socket proxy; TLS 1.2 and 1.3 only; HTTP/3 (the same port open on UDP); HSTS; security headers and CSP for the SPA; compression.
- [ ] Post-quantum: Traefik negotiates the hybrid key exchange X25519MLKEM768 by default with TLS 1.3 clients through Go's defaults; setting `curvePreferences` replaces that list, so leave it unset or list X25519MLKEM768 first. Post-quantum certificates do not exist yet (Let's Encrypt plans Merkle Tree Certificates for 2027).
- [ ] ForwardAuth with `maxBodySize` and `maxResponseBodySize` set.
- [ ] Rate-limit middleware per address with an IPv6 /64 or /48 grouping; `respondingTimeouts`; access log without query strings.
- [ ] Routers: `/api` without the strip that hands the app `/v1/...` (README Phase 2); nothing public for `/docs`, `/openapi.json`, `/metrics`, `/health/startup`, `/health/ready`, `/admin` or `/sqladmin` (known issue 19; the taskiq dashboard is gone since 2026-12-22).
- [ ] `FRONTEND_URL`, `CORS_ORIGINS` and `FORWARDED_ALLOW_IPS` set in the stack (known issue 30).
- [ ] The frontend is served by a small static server container; Traefik itself serves no files (frontend decision F6 needs this correction).
- *SSL Labs grade A+; `/metrics` from the internet answers 404.*

### I3 Application stack

- [ ] Images pinned by digest; read-only root file system with `tmpfs`; `cap_drop: ALL`; `no-new-privileges`; non-root users; resource limits; health checks; `update_config` with `start-first` and rollback; `stop_grace_period`.
- [x] Dockerfile: copy pinned `uv` 0.13.8; BuildKit cache mounts; `UV_COMPILE_BYTECODE=1`; digest-pinned Python 3.14 slim; non-root runtime; exec-form entrypoint and healthcheck. Verified local `linux/amd64` build 2026-12-20.
- [ ] Decide `psycopg[c]` versus `psycopg[binary]`; finish runtime hardening in the Swarm stack.
- [ ] Networks: `edge` (Traefik and the public services), `backend` (API, worker, data services; `internal` where no outbound traffic is needed), `monitoring`. Outbound traffic only for SMTP, IMAP, the AI providers and the backup target.
- [ ] Keep production and staging as independent deployments with separate secrets, volumes, databases, state/cache services and networks; size staging below production. Promote the same tested backend digest between them; build frontend images separately from the same commit for environment-specific settings. Test remains short-lived CI infrastructure.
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

- [ ] Run Prometheus, Alertmanager, Grafana, Loki and Tempo on a separate monitoring server in the VPC. Run Alloy and service/node exporters on the monitored hosts; send or scrape telemetry over private, firewall-restricted paths. Separate dashboards, alert labels, retention and access by environment. Test relies on CI results and does not require a permanent full monitoring stack.
- [ ] Pin monitoring images; Prometheus scrapes environment-specific private targets, with metrics endpoints reachable only from the monitoring server; the `api` job's `metrics_path` is `/metrics`. Configure Grafana with `allow_embedding = true` and `[auth.proxy]` (`header_name = X-WEBAUTH-USER`, `whitelist` set to Traefik's address) and its admin password from a secret; run cAdvisor without `privileged` where possible.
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
- [ ] `pre-commit` or `prek` with ruff, ty, gitleaks and `uv lock --check`.
- [ ] `.env` template complete for every new setting; decide whether a separate `.env.example` is still needed.

### Q2 CI and supply chain

- [ ] CI platform (D5). **Done 2026-12-12** ([ADR 0033](adr/0033-ci-on-github-actions-and-test-tooling.md)): GitHub Actions with `uv lock --check`, ruff (including `S`), ty, pytest with coverage (`alembic check` and pytest-alembic inside), `uv audit`. Open: gitleaks, semgrep, OpenAPI lint and a diff against the previous release.
- [ ] Image: build, Trivy and Grype, CycloneDX SBOM attached, cosign signature, SLSA provenance.
- [ ] Renovate for `uv.lock`, base images and CI actions (pinned by SHA).
- [ ] Conventional Commits enforced; changelog and version tags generated.

### Q3 API contract

- [ ] `ETag` and `If-Match` on mutable resources (412 on mismatch).
- [ ] Response examples in OpenAPI; CI export of the schema.

### Q4 Tests and performance

- [ ] Every module item ships with the tests of the definition of done.
- [x] Schemathesis against the OpenAPI schema (every CI run, 10x weekly); mutation testing (mutmut) weekly on the unit-tested security building blocks ([ADR 0033](adr/0033-ci-on-github-actions-and-test-tooling.md)). Open: mutating `auth/service/` against the integration tests (needs a shared test database and serial runs).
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
| 21 no dead-letter queue | M2.1, closed 2026-12-22 |
| 22, 24 retry schedules | M2.1, closed 2026-12-22 |
| 30 stack without `FRONTEND_URL`, `CORS_ORIGINS`, `FORWARDED_ALLOW_IPS` | I2 |
| 35, 36 idempotency edge cases | M0.8 (request timeout), M1.3 (API-key principal) |
| 37 idempotent responses with personal data | M1.4 |
| 38 login holds a pooled connection during Argon2 | M1.3 |
| 39 `display_name` cannot be cleared | M1.4 |
| 40 placeholder preferences and profile picture (the 2FA stubs went with M1.0, the roles and permissions with M1.1) | M1.4 |
| 41 sqladmin export of the user list | M2.6 |
| 42 non-ASCII email addresses | M2.4 |
| 43 no cumulative cap on MFA code guesses | M1.3 |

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
