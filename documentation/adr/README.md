# Architecture decision records

Decisions that shape the backend. Each record uses the [MADR 4.0](https://adr.github.io/madr/) format. A decision taken from the README's [Open decisions](../../README.md#open-decisions) table gets an ADR, and the table row links to it.

Naming: `NNNN-kebab-title.md`, numbered in the order the decisions were taken. A record is never rewritten after acceptance. A later decision supersedes it with a new ADR and a status change.

The first eight decisions were taken by the owner on 2026-11-16, the next two on 2026-11-17, ADR 0011 (open decision D6) was recorded on 2026-11-22, and ADR 0012 (open decision D10) the same day. ADRs 0001 to 0011 are implemented in steps S1–S3 of the 2026-11 cleanup (S1 structure, S2 taskiq reliability, S3 style pass, strict ruff/mypy, docs); ADR 0012 in step B1.1 of review phase 2 (data layer). ADR 0013 (open decision D4) and ADR 0014 (open decision D9) were decided and implemented on 2026-11-23. ADRs 0015 and 0016 were decided on 2026-12-07 with the rest of the API contract (review phase 2, block B2), and ADR 0017 with it, implemented on 2026-12-08. ADR 0018 was decided on 2026-12-09 with the code clean-up before roles and permissions. ADRs 0019 and 0020 record owner decisions of the roadmap rewrite of 2026-12-10 and were implemented with Roadmap M0.1, ADR 0024 with M0.3, ADR 0025 with M0.4, ADR 0029 with M0.6 (2026-12-11). ADR 0030 replaced ADR 0011 on 2026-12-11, after ty 1.0. ADR 0031 was decided and implemented with Roadmap M1.0 on 2026-12-11, ADR 0032 on 2026-12-12 with the move of the account code to `users`. ADRs 0022 and 0023 were decided on 2026-12-11 while refining Roadmap M1. ADR 0022 was accepted on 2026-12-12 with the build of M1.1, with amendments of that day; ADR 0023 was accepted on 2026-12-19 with the last slice of M1.2; it has amendments of 2026-12-12 for the slicing of M1.2, row-level security and the dropped permission cache (ADR 0022 notes the cache decision too), of 2026-12-13 for invitations and of 2026-12-19 for custom roles, the transfer and groups. ADR 0021 (admin session, audience and step-up) was decided and implemented on 2026-12-19 with the first slice of the admin plane (M2.6, with the step-up of M1.3); the manifest shape will amend it. ADR 0034 was decided and implemented on 2026-12-20 with Roadmap M2.3. The numbers 0026 to 0028 are reserved for the deployment, storage and AI decisions.

| ADR | Title | Status | Date | Open decision |
|---|---|---|---|---|
| [0001](0001-core-and-module-contract.md) | Core and module contract | accepted, amended by 0008, 0019, 0020 | 2026-11-16 | |
| [0002](0002-rfc9457-errors-plain-responses-api-v1.md) | RFC 9457 errors, plain responses, `/api/v1` | accepted | 2026-11-16 | D1 |
| [0003](0003-caching-via-cached-decorator.md) | Caching via a `@cached` decorator | accepted | 2026-11-16 | |
| [0004](0004-logging-stdout-only.md) | Logging to stdout only | accepted | 2026-11-16 | |
| [0005](0005-single-asgi-request-middleware.md) | One ASGI request middleware | accepted | 2026-11-16 | |
| [0006](0006-slim-admin-via-services.md) | Slim admin that calls services | accepted, amended by 0020 | 2026-11-16 | |
| [0007](0007-test-split-unit-integration.md) | Test split: unit and integration | accepted | 2026-11-16 | |
| [0008](0008-module-layout-and-users-auth-split.md) | Fixed module layout, users separate from auth, core consolidation | accepted, amended by 0018, 0019, 0025; URL part superseded by 0032 | 2026-11-16 | |
| [0009](0009-taskiq-redis-stream-broker-and-delayed-retries.md) | Taskiq on a Redis stream with acknowledgements and delayed retries | accepted | 2026-11-17 | |
| [0010](0010-token-emails-rekeyed-in-the-worker.md) | Token emails are re-keyed in the worker; tasks get a database session | accepted, amended by 0024 | 2026-11-17 | |
| [0011](0011-type-checking-mypy-and-pyright-strict.md) | Type checking: mypy and pyright strict are gates, ty is informational | superseded by 0030 | 2026-11-22 | D6 |
| [0012](0012-schema-conventions-uuidv7-value-enums-usernames.md) | Schema conventions: UUIDv7 keys, model mixins, constraint names, checked VARCHAR enums, case-insensitive usernames | accepted | 2026-11-22 | D10 |
| [0013](0013-rate-limiting-in-the-app-on-redis.md) | Rate limiting in the app on Redis, and a request body limit | accepted | 2026-11-23 | D4 |
| [0014](0014-idempotency-keys-in-postgres-same-transaction.md) | Idempotency keys in PostgreSQL, in the transaction of the business write | accepted | 2026-11-23 | D9 |
| [0015](0015-refresh-token-reuse-interval.md) | A short reuse interval for the previous refresh token | accepted | 2026-12-07 | |
| [0016](0016-forced-password-change-as-restricted-session.md) | A forced password change makes the account a restricted session | accepted | 2026-12-07 | |
| [0017](0017-cursor-pagination.md) | Cursor pagination in the core | accepted, amended 2026-12-19 (sorting, total) | 2026-12-08 | |
| [0018](0018-service-and-crud-packages.md) | A module's service and crud may be packages | accepted, amended by 0032 | 2026-12-09 | |
| [0019](0019-default-module-set-and-layers.md) | A default module set in three layers | accepted | 2026-12-10 | |
| [0020](0020-module-contract-v2.md) | Module contract v2: a module declares everything the platform aggregates | accepted, amended by 0029 and 0034 | 2026-12-10 | D2 (admin contributions) |
| [0021](0021-admin-session-audience-and-step-up.md) | Admin plane: a separate admin session with its own audience, cookie and step-up | accepted, amended 2026-12-19 (idle timeout), 2026-12-21 (manifest) | 2026-12-19 | |
| [0022](0022-permissions-platform-roles-and-declared-permissions.md) | Permissions in PostgreSQL: fixed role sets, permissions declared by modules, platform roles | accepted, amended 2026-12-12 | 2026-12-12 | D3 |
| [0023](0023-organizations-roles-groups-and-resource-access.md) | Organizations: memberships, several roles per member, groups, custom roles with limits, resource access | accepted 2026-12-19, amended 2026-12-12, 2026-12-13 and 2026-12-19 | 2026-12-11 | |
| [0024](0024-transactional-outbox-and-inbox.md) | Transactional outbox with topics, a relay process and an inbox | accepted | 2026-12-10 | |
| [0025](0025-tamper-evident-audit-trail.md) | Tamper-evident audit trail: pseudonymised hash chain, sealer, checkpoints, 365-day retention | accepted, amended by 0034; note 2026-12-21 (reason text) | 2026-12-10 | |
| [0029](0029-runtime-flags-settings-and-kill-switches.md) | Runtime flags, settings and kill switches: PostgreSQL snapshot per process, announced over Redis pub/sub | accepted, amended 2026-12-21 (admin API in `config`, reasons) and 2026-12-22 (`RUNTIME_*` environment defaults, settings moved from the environment, `GET /config`) | 2026-12-11 | |
| [0030](0030-type-checking-with-ty.md) | Type checking with ty as the only gate | accepted | 2026-12-11 | D6 |
| [0031](0031-second-factor-totp-and-login-challenge.md) | MFA: TOTP with recovery codes, a login challenge, and a schema open for more methods | accepted | 2026-12-11 | |
| [0032](0032-code-follows-the-url-split.md) | The code follows the URL split: `users` for `/users/me`, `auth` for `/auth`; router packages | accepted | 2026-12-12 | |
| [0033](0033-ci-on-github-actions-and-test-tooling.md) | CI on GitHub Actions, with generated and mutation tests | accepted | 2026-12-12 | D5 |
| [0034](0034-entity-references-and-audit-search.md) | Entity references in the module contract; the audit search, with verifications as audit events | accepted | 2026-12-20 | D15 (stays open) |
| [0035](0035-job-tracking-dead-letters-and-the-jobs-module.md) | Job tracking, a dead-letter queue and the `jobs` admin module, on taskiq | accepted, amended 2026-12-22 (as built) | 2026-12-22 | |

Conventions that follow from these decisions are in [AGENTS.md](../../AGENTS.md).
