# Database

How the backend talks to PostgreSQL: engine and sessions, transactions, query rules and migrations. Form: explanation with reference tables. The tables are described in [Schema](#schema-users-and-auth) below; the rules for code are in [AGENTS.md → Database and migrations](../AGENTS.md#database-and-migrations).

## Stack

| Part | Choice |
|---|---|
| Database | PostgreSQL 18 (`compose.dev.yaml`, the test containers). The Swarm stack still runs 16 ([Roadmap I3](roadmap.md#i3-application-stack)) |
| ORM | SQLAlchemy 2.1, async, `Mapped[...]` and `mapped_column`, `select()`; no legacy `Query` |
| Driver | psycopg 3 (`postgresql+psycopg`), the only driver. A `postgresql+asyncpg` or `+psycopg2` URL is refused |
| Migrations | Alembic with an async `env.py` |

The versions are in `uv.lock`.

## Configuration

The connection is configured as fields, not as a URL: `DB_HOST`, `DB_PORT`, `DB_NAME` and one password per role ([README → Configuration](../README.md#configuration), with the pool settings). The role names are fixed in code (`DatabaseRole` in `app.core.config`), because the migrations grant to them. `DatabaseSettings.database_url(role)` builds the `postgresql+psycopg` URL with SQLAlchemy's `URL.create`, so a password needs no URL escaping. Only the passwords are secrets, and each process gets only its own: the API, the worker and the relay `DB_APP_PASSWORD`, the migrate job `DB_OWNER_PASSWORD`, `db bootstrap` all three. Alembic and the `db` commands build only `DatabaseSettings` (`database_settings()`), never the application's `Settings`.

### Roles

The application never connects as the schema owner. Three login roles separate the rights:

| Role | Used by | Rights |
|---|---|---|
| `app_owner` | Alembic (`DB_OWNER_PASSWORD`) | owns the database, the schema `public` and every table; runs the DDL |
| `app_rw` | API, worker, relay and CLI (`DB_APP_PASSWORD`) | `SELECT`, `INSERT`, `UPDATE`, `DELETE` on every table, `USAGE` on sequences; only `SELECT` on `alembic_version`; on the audit tables no `UPDATE` or `DELETE` and on `audit_events` `INSERT` of the request columns only ([audit.md](audit.md#rights)); no `TRUNCATE`, no DDL. `statement_timeout` 30 s, `idle_in_transaction_session_timeout` 60 s |
| `app_ro` | read-only tools (`DB_READONLY_PASSWORD`) | `SELECT` on every table; `default_transaction_read_only`, `statement_timeout` 60 s |

Roles belong to the cluster, not to one database, so Alembic does not create them. `python -m app.cli db bootstrap` does, as a superuser ([The db commands](#the-db-commands)):

- Each role gets the password of its variable. The variables are the only place a password lives; a changed value rotates the password on the next run. The defaults are the role names (public dev values); outside `dev` and `unittest` the command refuses them.
- libpq hashes the password before it is sent (`PQencryptPasswordConn`), so the server only sees the SCRAM verifier, and a log of DDL statements never holds a password.
- It sets `NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS` and the timeouts below, creates the database when it is missing, and makes `app_owner` the owner of the database and of `public`. It can run again.
- The superuser is never configured. `--superuser` names it (default `postgres`); it connects to the maintenance database `postgres` on `DB_HOST:DB_PORT`, and libpq finds its password in `PGPASSWORD` or `~/.pgpass`. On a terminal without either the command asks for it.
- The integration tests run the same function in their container. A deployment runs the command with its own passwords ([Roadmap I1](roadmap.md#i1-infrastructure-repository-and-provisioning)).

The revision `grant_app_roles` grants on the existing tables and sets the owner's default privileges, so a table of a later revision needs no `GRANT` of its own. A revision that must deny `app_rw` something revokes it explicitly, as `c3d81f0b6a27` does for the audit tables.

The timeouts are the app-side bound of a request: a stuck query or a transaction left open cannot hold a pooled connection, and the row locks it holds, for longer. A batch task that needs more sets `SET LOCAL statement_timeout` in its own transaction.

Pool values are **per process**. Every API process and every taskiq worker process opens its own pool of `DB_POOL_SIZE` plus up to `DB_MAX_OVERFLOW` connections, so PostgreSQL's `max_connections` must cover all of them. Up to `(API processes + worker processes) × (DB_POOL_SIZE + DB_MAX_OVERFLOW)` connections can be open at once.

## Engine and sessions

`src/app/core/database.py`:

- `build_engine(settings)` creates the async engine: `pool_pre_ping=True` (stale connections are discarded), `hide_parameters=True` (bound values stay out of SQL error messages), `connect_timeout` from `DB_CONNECT_TIMEOUT`, no echo. It logs the URL with the password masked. psycopg prepares a statement on the server once it ran `prepare_threshold` (default 5) times on one connection. That is fine against PostgreSQL directly; behind PgBouncer in transaction mode it needs PgBouncer 1.21 or later with `max_prepared_statements`, or `prepare_threshold=None`.
- `create_session_factory()` returns an `async_sessionmaker` with `expire_on_commit=False`, `autoflush=False` and the session class `OrgBoundSession`, which re-applies an organization binding in every transaction ([Row-level security](#row-level-security)). `create_app()` creates it unbound; the lifespan binds it to the engine after a `SELECT 1` check and unbinds it on shutdown.
- `DbSession` is `Annotated[AsyncSession, Depends(get_db)]`. Use it in routes and dependencies; never create an `AsyncSession` yourself. `get_db` rolls the session back when the request raises.
- `Base` is the declarative base of every model. Its metadata carries SQLAlchemy's naming convention, so every constraint gets a deterministic name: `pk_<table>`, `uq_<table>_<column>`, `fk_<table>_<column>_<referred table>`, `ck_<table>_<name>`, `ix_<column label>` for an unnamed index ([ADR 0012](adr/0012-schema-conventions-uuidv7-value-enums-usernames.md)).
- The mixins `UUIDPrimaryKey`, `CreatedAt` and `Timestamps` and the column type helper `value_enum` give a model the conventions below ([Model conventions](#model-conventions)).
- `utcnow()` returns a timezone-aware UTC `datetime` for comparisons with timestamp columns.
- Nothing is created at import time. The engine and the pool exist only inside the lifespan (API) and in a worker's startup hook.

On Windows psycopg needs a `SelectorEventLoop`; the lifespan fails fast with a clear message on the default `ProactorEventLoop` ([README → Quick start](../README.md#quick-start)).

## Model conventions

Every table of the built-in modules follows these rules, and a new module gets them from `app.core` ([modules.md](modules.md#step-2-the-model)):

| Rule | How |
|---|---|
| Primary key | `UUIDPrimaryKey`: `id uuid`, a UUIDv7 generated in Python (`uuid.uuid7()`), no server default. A table whose ids must not reveal their creation time declares its own `id` with `default=uuid.uuid4` instead |
| Timestamps | `CreatedAt` (`created_at`) for rows that never change; `Timestamps` (`created_at`, `updated_at`) for rows that do. `timestamptz`, NOT NULL, `server_default=now()`. The ORM reads `created_at` back with `INSERT ... RETURNING` and sets `updated_at` on every UPDATE it emits; an `update()` statement sets `updated_at=func.now()` itself |
| Enums | `value_enum(MyEnum)`: VARCHAR(64) that stores `member.value`, with a CHECK constraint `ck_<table>_<lower-case class name>` on the values. No PostgreSQL enum types: they cannot drop a value |
| Constraint names | from the naming convention; give a CHECK constraint a short `name`, the convention adds the prefix and the table |
| Indexes | one for every foreign key and every filter or sort column, named explicitly or by the convention |
| Case-insensitive uniqueness | a unique index on `lower(column)`, and queries that filter on the same expression |
| Data of one organization | an `org_id` column, an index on it and a row-level security policy ([Row-level security](#row-level-security)) |

**Changing an enum.** Adding or removing a value is a migration: drop the CHECK constraint and create it with the new values (`op.drop_constraint("ck_<table>_<name>", "<table>", type_="check")`, then `op.create_check_constraint(...)`). Autogenerate does not detect a changed value, and `alembic check` does not either; `tests/integration/core/test_migrations.py` fails until the migration exists. Remove a value only after no row holds it. On a large table create the new constraint `NOT VALID` and validate it in a second step, so the table is not locked while every row is checked: `op.create_check_constraint(..., postgresql_not_valid=True)`, then `ALTER TABLE ... VALIDATE CONSTRAINT` inside `op.get_context().autocommit_block()` (it takes only SHARE UPDATE EXCLUSIVE). Revision `9aa625ed85af` is the template.

## Transactions

The service owns the transaction: it calls `await db.commit()` once per use case, when its work is done, and publishes the outbox messages of its background work before that commit ([outbox.md](outbox.md)). A crud function never commits or rolls back; it may `flush()` to get generated values or to raise an `IntegrityError` where the service can map it ([modules.md](modules.md#step-5-the-queries)). `tests/unit/core/test_crud_transactions.py` checks every module's `crud.py`. A service commits a second time within a use case only on purpose, with a comment saying why: to keep writes that a following error would roll back, or to release a row lock before slow work such as Argon2 hashing. The `auth` flows that do this are listed in [authentication.md → Serialisation](authentication.md#serialisation). `get_db` never commits; it rolls back when the request raises.

On a route marked `Idempotent` the guard inserts the `idempotency_keys` row into the request's session before the service runs, so the row commits with the service's first commit, and commits once more after the route to store the response ([Schema: `idempotency_keys`](#schema-idempotency_keys-core)). The service of such a route ends a read transaction with `commit()`, never with `rollback()` on its success path: a rollback would discard the key row ([module-features.md](module-features.md#making-a-route-idempotent)).

`expire_on_commit=False` means objects keep their loaded values after a commit, without a hidden reload. Re-read an object after a commit when another transaction may have changed it.

## Queries

- Use `select()` with explicit columns or entities, and `await db.execute(...)`.
- Avoid lazy loads in async code (they raise): use `selectinload` or `joinedload` in the query, or `await db.refresh(obj, [...])`.
- Return ORM objects from crud and service functions and convert them to response models in the service or router; never return an ORM object from a route.
- Bound every list: a list route uses `Pagination` and `paginate` from `app.core` (keyset pages on a UUID key, `limit` at most 100), with an index on the filter columns and the key ([module-features.md](module-features.md#listing-with-pagination)).
- Lock rows in the documented order: `idempotency_keys` → `invitations` → `email_tokens` → `users` → `sessions` → `password_credentials` → ... → `organizations` → `memberships` → `org_roles` → `org_role_permissions` → `org_role_changes` → `org_groups` → `org_group_members` → `org_role_assignments` → `dead_letters` → `job_dispatches` ([authentication.md](authentication.md#serialisation)). The key row of a marked route is always the request's first lock (taken by its insert, before the service runs), so a parallel request with the same key waits there and never holds a business lock while it waits.
- Database error text can contain user data. Code that reacts to a database error uses `constraint_name(exc)` or the SQLSTATE from `app.core`, and logs with `log_unexpected_error`.

## Row-level security

Row-level security (RLS) isolates the tables that hold one organization's data. It is a second line behind the `org_id` filter of every query: a query that forgets the filter still returns only the bound organization's rows. Explanation of the model: [organizations.md](organizations.md#row-level-security).

**Convention.** A table inside one organization has an `org_id` column (a foreign key to `organizations.id`, indexed) and the policy below. The tables `organizations`, `memberships` and `invitations` have no policy: they are the index for lookups across organizations, and every query on them filters explicitly. Today `org_roles`, `org_role_permissions`, `org_role_changes`, `org_role_assignments`, `org_groups` and `org_group_members` are isolated; a module adds its own tables the same way.

**Binding.** `bind_org(db, org_id)` from `app.core` sets the transaction-local setting `app.org_id` (`ORG_SETTING`) with `set_config(..., true)` and remembers the id on the session. `OrgBoundSession`, the session class of `create_session_factory()`, sets it again at the start of every later transaction of that session, so a service that commits twice stays bound. Transaction-local settings also work behind PgBouncer in transaction mode. A route gets the binding from `OrgMember`; a task calls `bind_org` itself. A session that is not bound sees no row of an isolated table and cannot insert one.

**Policy.** Write it by hand in the revision: autogenerate neither sees nor writes policies. This is the template (the real one is in revision `5643424e95fc`):

```python
_ORG_MATCH = "org_id = NULLIF(current_setting('app.org_id', true), '')::uuid"

op.execute("ALTER TABLE photos ENABLE ROW LEVEL SECURITY")
op.execute(
    f"CREATE POLICY photos_org_isolation ON photos "
    f"USING ({_ORG_MATCH}) WITH CHECK ({_ORG_MATCH})"
)
```

- `USING` limits what a statement reads, updates and deletes; `WITH CHECK` limits what it inserts or changes a row into.
- `NULLIF` is needed because of `''`. `current_setting('app.org_id', true)` returns NULL before the setting was ever used on the connection, but `''` after a transaction-local setting has ended. The cast `''::uuid` raises an error; `NULLIF` turns `''` into NULL, and `org_id = NULL` matches no row.
- The roles of the application are not table owners and not `BYPASSRLS` (`db bootstrap` sets `NOBYPASSRLS` on all three, `db check` verifies it), so the policy applies to them without `FORCE ROW LEVEL SECURITY`. The owner `app_owner` bypasses it: migrations and the test cleanup see every row. Never connect the application as the owner.
- The `DELETE` and `TRUNCATE` revokes for history tables are separate statements of the same revision.
- A query that must read across organizations on purpose (a report over every organization) does not bypass the policy for the application role. It goes through a `SECURITY DEFINER` function owned by `app_owner`, created in a revision, with a fixed `search_path` (`pg_catalog, pg_temp`), qualified table names, `EXECUTE` revoked from `PUBLIC` and granted to `app_rw` only, and a result that holds no organization's data. Revision `003b23b151c8` (`org_role_permission_names()`) is the template.

## Schema: users and auth

The tables of the built-in `users` and `auth` modules. Source of truth: the models (`src/app/modules/users/models.py` for every table but `login_challenges`, which is in `src/app/modules/auth/models.py`; [ADR 0032](adr/0032-code-follows-the-url-split.md)) and the Alembic migrations. This section was checked on 2026-12-07 against `\d <table>` of a database migrated to the head revision.

All primary keys are UUIDv7 generated in the application (`pk_<table>`). `created_at` and `updated_at` have the server default `now()`, and `users.password_change_required` has `false` (its revision added it to existing rows); the other defaults (`uuid7()`, `False`, `0`) are set by SQLAlchemy, so those columns have no server default. Timestamps are `timestamptz` in UTC. Your own modules follow the same rules: see [Model conventions](#model-conventions).

```
users 1 ── 1 password_credentials
users 1 ── n sessions
users 1 ── n email_tokens
users 1 ── n mfa_methods        (one per method)
users 1 ── n mfa_recovery_codes
users 1 ── n login_challenges
```

Their audit events are in the core tables ([Schema: audit trail](#schema-audit-trail-core)).

### `users` (module `users`)

The identity of an account.

| Column | Type | Null | Notes |
|---|---|---|---|
| `id` | uuid | no | primary key |
| `username` | varchar(64) | no | unique regardless of case (unique index `uq_users_lower_username` on `lower(username)`), stored in the casing given at registration; ASCII letters, digits, `-` and `_` (checked by the request schema) |
| `email` | varchar(255) | no | unique (`uq_users_email`); stored lower case |
| `display_name` | varchar(128) | yes | |
| `is_active` | boolean | no | `false` blocks login, refresh and access tokens |
| `is_email_verified` | boolean | no | |
| `is_locked` | boolean | no | with `locked_until` NULL: admin lock; with a time: timed lock |
| `failed_login_attempts` | integer | no | counter for the timed lock |
| `locked_until` | timestamptz | yes | end of a timed lock |
| `password_changed_at` | timestamptz | yes | credential version: set by every password change and reset, not by a rehash; NULL = never changed. A login succeeds only if it is unchanged since the login read the hash ([authentication.md](authentication.md#serialisation)) |
| `password_change_required` | boolean | no | server default `false`. Set by the admin action "Force password change", cleared by every password change or reset; while set, `CurrentUser` answers 403 ([authentication.md](authentication.md#forced-password-change)). On `users`, not on the credential, so the check costs no query |
| `created_at`, `updated_at` | timestamptz | no | |
| `last_login_at` | timestamptz | yes | |
| `lock_notice_sent_at` | timestamptz | yes | when the last account-locked mail went out; the next one waits 24 hours ([authentication.md](authentication.md#emails)) |

Lock semantics are in [authentication.md](authentication.md#two-kinds-of-lock).

### `password_credentials` (module `auth`)

One row per user.

| Column | Type | Null | Notes |
|---|---|---|---|
| `id` | uuid | no | primary key |
| `user_id` | uuid | no | unique (`uq_password_credentials_user_id`), foreign key to `users.id` `ON DELETE CASCADE` |
| `password_hash` | varchar(512) | no | Argon2id hash |
| `created_at`, `updated_at` | timestamptz | no | |

### `sessions` (module `auth`)

One row per refresh token. A rotated token stays as a row so reuse can be detected. CHECK `ck_sessions_expires_within_family`: `expires_at <= family_expires_at`.

| Column | Type | Null | Notes |
|---|---|---|---|
| `id` | uuid | no | primary key |
| `user_id` | uuid | no | foreign key `ON DELETE CASCADE`; index `ix_sessions_user_id`; with `family_id` in the partial index `ix_sessions_user_id_family_id_active` (below) |
| `token_hash` | varchar(64) | no | SHA-256 of the refresh token; unique (`uq_sessions_token_hash`) |
| `family_id` | uuid | no | all rotations of one login share it; index `ix_sessions_family_id` |
| `is_revoked` | boolean | no | |
| `revoke_reason` | varchar(64) | yes | for example `rotated`, `superseded` (replaced by a tolerated reuse of its predecessor), `logout_all`, `password_reset`. Presenting a `rotated` or `superseded` token again is reuse |
| `replaced_by_id` | uuid | yes | the session that replaced this one (a rotation, or a tolerated reuse within `REFRESH_TOKEN_REUSE_INTERVAL_SECONDS`). No foreign key and no index: it is only followed by primary key, and the row that points is never deleted after the row it points at ([ADR 0015](adr/0015-refresh-token-reuse-interval.md)) |
| `expires_at` | timestamptz | no | `auth.refresh_token_expire_days` after creation, at most `family_expires_at` |
| `family_expires_at` | timestamptz | no | absolute end of the family: `auth.session_max_lifetime_days` after the login, copied on rotation; index `ix_sessions_family_expires_at` |
| `amr` | varchar(16)[] | no | the `amr` claim of the login (RFC 8176): `{pwd}`, `{pwd,otp,mfa}` or `{pwd,mfa}`; server default `{pwd}`; copied on every rotation ([authentication.md](authentication.md#second-factor)) |
| `audience` | varchar(16) | no | `user` (public sign-in) or `admin` (admin sign-in); value enum `SessionAudience`, CHECK `ck_sessions_sessionaudience`; server default `user`. The refresh, logout and list queries of one sign-in filter on their audience, so a token of the other is never accepted |
| `auth_time` | timestamptz | no | last proof of authentication of the family: the login, or the latest step-up with a second factor; copied on every rotation, like `amr`. Server default `now()` only for writers that do not know the column (the previous release during a rolling update); the application always sets it. Rows from before revision `f443be92b8a4` got their family's first `created_at` |
| `device_id`, `device_name` | varchar(255) | yes | from the `X-Device-*` headers, cut to 255 characters; NULL once the session is rotated |
| `ip_address` | varchar(45) | yes | NULL once the session is rotated |
| `user_agent` | varchar(512) | yes | cut to 512 characters; NULL once the session is rotated |
| `created_at` | timestamptz | no | |
| `revoked_at` | timestamptz | yes | |

The partial index `ix_sessions_user_id_family_id_active` on `(user_id, family_id) WHERE is_revoked = false` serves `GET /users/me/sessions`, which pages a user's live sessions along `family_id` ([authentication.md](authentication.md#managing-sessions)). It holds only unrevoked rows, so the rotated rows that pile up per user stay out of it. The query filters with `is_revoked = false`, not `IS false`: PostgreSQL proves only the former to imply the index predicate (checked with `EXPLAIN` on PostgreSQL 18). `audience` is deliberately not in the index: a user has a few live sessions, so filtering it from the heap rows the scan reads anyway costs nothing measurable, and an admin list over both audiences keeps the index order (`EXPLAIN (ANALYZE, BUFFERS)` on 1.2 million rows, 60,000 live, PostgreSQL 18, 2026-12-19: 5 buffers with the filter, 4 with `audience` as second key column, which made the list over both audiences sort).

The nightly `users.cleanup` task deletes a session `users.cleanup_retention_days` after its family's end, or after its revocation if that came later ([authentication.md](authentication.md#cleanup)).

### `email_tokens` (module `auth`)

Single-use tokens mailed to a user. Only the SHA-256 hash of the token value is stored.

| Column | Type | Null | Notes |
|---|---|---|---|
| `id` | uuid | no | primary key; this id, not the token, goes into the task |
| `user_id` | uuid | no | foreign key `ON DELETE CASCADE`; index `ix_email_tokens_user_purpose` (`user_id`, `purpose`) |
| `purpose` | varchar(64) | no | CHECK `ck_email_tokens_emailtokenpurpose`: `verify_email`, `change_email`, `reset_password` |
| `token_hash` | varchar(64) | no | index `ix_email_tokens_token_hash` |
| `new_email` | varchar(255) | yes | the requested address of a `CHANGE_EMAIL` token |
| `previous_email` | varchar(255) | yes | the replaced address, set when a change is confirmed, so the worker can notify it |
| `expires_at` | timestamptz | no | index `ix_email_tokens_expires_at` |
| `used_at` | timestamptz | yes | set when the token is redeemed |
| `invalidated_at` | timestamptz | yes | set when a newer token or a security event closes it |
| `created_at` | timestamptz | no | written by the application (`utcnow()`, the clock of `users.password_changed_at`); the server default only fills rows written outside the ORM. A token not created after the owner's `password_changed_at` is dead ([authentication.md](authentication.md#pending-email-tokens)) |

The cleanup task deletes closed tokens, and with them `new_email` and `previous_email`, after the retention.

### `mfa_methods` (module `users`)

An MFA method a user set up; pending until `confirmed_at` is set. Unique `uq_mfa_methods_user_id_method` (`user_id`, `method`): one method of each type per user.

| Column | Type | Null | Notes |
|---|---|---|---|
| `id` | uuid | no | primary key |
| `user_id` | uuid | no | foreign key `ON DELETE CASCADE`; covered by the unique index |
| `method` | varchar(64) | no | CHECK `ck_mfa_methods_mfamethodtype`: `totp`. SMS or email add a value with a migration that replaces the CHECK |
| `secret_encrypted` | text | yes | TOTP: the secret, AES-256-GCM under `TOTP_ENCRYPTION_KEY`, as `v1:<base64>`; bound to `user_id` and `id` |
| `target` | varchar(255) | yes | the phone number or address a method that sends codes uses; unused so far |
| `label` | varchar(64) | yes | the user's name for the authenticator |
| `confirmed_at` | timestamptz | yes | NULL: a setup waiting for its first code; deleted by the cleanup after a day |
| `last_used_step` | bigint | yes | TOTP: the step of the last accepted code; that step and every earlier one are refused |
| `last_used_at` | timestamptz | yes | |
| `created_at`, `updated_at` | timestamptz | no | index `ix_mfa_methods_created_at` (cleanup of pending setups) |

### `mfa_recovery_codes` (module `users`)

Ten single-use codes per user, created with the first MFA method. Only the SHA-256 hash of the normalised code (80 random bits) is stored.

| Column | Type | Null | Notes |
|---|---|---|---|
| `id` | uuid | no | primary key |
| `user_id` | uuid | no | foreign key `ON DELETE CASCADE`; index `ix_mfa_recovery_codes_user_id_code_hash` (`user_id`, `code_hash`) |
| `code_hash` | varchar(64) | no | |
| `used_at` | timestamptz | yes | set when the code signs someone in or confirms a change |
| `created_at` | timestamptz | no | |

### `login_challenges` (module `auth`)

A sign-in whose password matched, waiting for its MFA code. Only the SHA-256 hash of the challenge token is stored.

| Column | Type | Null | Notes |
|---|---|---|---|
| `id` | uuid | no | primary key |
| `user_id` | uuid | no | foreign key `ON DELETE CASCADE`; index `ix_login_challenges_user_id` |
| `token_hash` | varchar(64) | no | unique (`uq_login_challenges_token_hash`) |
| `expires_at` | timestamptz | no | `auth.login_challenge_ttl_seconds` after the password step; index `ix_login_challenges_expires_at` |
| `attempts` | integer | no | server default `0`; codes tried, at most `auth.login_challenge_max_attempts` |
| `consumed_at` | timestamptz | yes | set by the sign-in that used it |
| `password_changed_at` | timestamptz | yes | `users.password_changed_at` at the password step; a change since ends the challenge |
| `login_method` | varchar(16) | yes | `username` or `email` (value enum, CHECK `ck_login_challenges_loginmethod`): how the password step named the account, for the MFA step's audit event; `NULL` on challenges opened before revision `9d8a2544c68c` |
| `audience` | varchar(16) | no | `user` or `admin` (value enum `SessionAudience`, CHECK `ck_login_challenges_sessionaudience`), server default `user`: only the MFA step of the same sign-in completes the challenge |
| `created_at` | timestamptz | no | |

The cleanup task deletes a challenge once it has expired or was used.

## Schema: audit trail (core)

The tables of the audit trail ([ADR 0025](adr/0025-tamper-evident-audit-trail.md), [audit.md](audit.md)). The models are in `src/app/core/audit/models.py`; importing `app.core` registers them. None has a foreign key to a module table.

`audit_events`:

| Column | Type | Null | Notes |
|---|---|---|---|
| `id` | uuid | no | primary key (UUIDv7 from the writer); partial index `ix_audit_events_unsealed` on `id` where `seq IS NULL` for the sealer |
| `occurred_at` | timestamptz | no | server default `now()`; `app_rw` cannot set it; index `ix_audit_events_occurred_at` |
| `actor_type` | varchar(16) | no | CHECK `ck_audit_events_actortype`: `user`, `admin`, `system`, `anonymous`, `api_key` |
| `actor_pseudonym` | uuid | yes | from `audit_subjects`; index `ix_audit_events_actor_pseudonym` |
| `org_id` | uuid | yes | no foreign key: the core does not depend on a module's table, `organizations` included |
| `event_type` | varchar(128) | no | `<module>.<value>`; index `ix_audit_events_event_type` |
| `target_type`, `target_ref` | varchar(32), varchar(64) | yes | `user` and the pseudonym for a user target; index `ix_audit_events_target` |
| `request_id` | varchar(128) | yes | the request's `X-Request-ID` |
| `details` | jsonb | no | server default `{}`; flat, no personal data |
| `chain` | date | yes | the UTC day the sealer chained the row; unique with `seq` (`uq_audit_events_chain_seq`) |
| `seq` | bigint | yes | place in the chain, from 1 without gaps |
| `prev_hash`, `row_hash` | varchar(64) | yes | hex SHA-256 ([audit.md](audit.md#the-chain)) |
| `sealed_at` | timestamptz | yes | CHECK `ck_audit_events_sealed_together`: the five chain columns are all NULL or all set |

`audit_subjects`: `pseudonym` (uuid, primary key, random), `user_id` (uuid, unique `uq_audit_subjects_user_id`), `created_at`. Deleted with the account (`audit_forget_subject`).

`audit_event_pii`: `event_id` (uuid, primary key, foreign key to `audit_events` `ON DELETE CASCADE`), `ip_address` (varchar(45)), `user_agent` (varchar(512)), `reason` (varchar(500), the free text of an `AuditReason`, [audit.md → Reasons](audit.md#reasons)). Outside the hash; deleted after `AUDIT_PII_RETENTION_DAYS` (90).

`audit_checkpoints`: `chain` (date, primary key), `last_seq` (bigint, 0 for a day without events), `head_hash` (varchar(64)), `closed_at` (timestamptz, server default `now()`). Kept after the day's events are pruned.

The functions `audit_row_hash`, `audit_seal_at`, `audit_seal`, `audit_verify`, `audit_prune`, `audit_purge_pii` and `audit_forget_subject` belong to the same revision; their rights are in [audit.md](audit.md#rights). The daily task `maintenance.audit_retention` deletes closed days after `AUDIT_RETENTION_DAYS` (365, the minimum) and client data after `AUDIT_PII_RETENTION_DAYS`.

## Schema: `idempotency_keys` (core)

The core's own table behind `Idempotency-Key` ([ADR 0014](adr/0014-idempotency-keys-in-postgres-same-transaction.md), [api.md](api.md#idempotency-keys)). The model is `IdempotencyKey` in `src/app/core/idempotency/models.py`; importing `app.core` registers it, so Alembic sees it with the module tables. It has no foreign key: the core does not depend on a module's table.

| Column | Type | Null | Notes |
|---|---|---|---|
| `id` | uuid | no | primary key (UUIDv7) |
| `scope` | varchar(300) | no | `user:<user id>`, or `route:<METHOD> <path template>` for an anonymous request; unique with `key` (`uq_idempotency_keys_scope`) |
| `key` | varchar(255) | no | the client's key as sent, without quotes |
| `fingerprint` | bytea | no | HMAC-SHA256 (32 bytes) of method, path, query string and body, keyed from `JWT_SECRET_KEY`; it cannot be tested against guessed passwords without that key |
| `response_status` | smallint | yes | CHECK `ck_idempotency_keys_response_status_range` (100 to 599); NULL while the request runs, or when its result was lost |
| `response_headers` | jsonb | yes | `[[name, value], ...]` of `Content-Type`, `Location`, `WWW-Authenticate` only |
| `response_body` | bytea | yes | the body as sent, at most 64 KiB; CHECK `ck_idempotency_keys_response_complete`: the three response columns are all NULL or all set |
| `created_at` | timestamptz | no | server default `now()`; index `ix_idempotency_keys_created_at` for the cleanup |

**Personal data.** A stored body can hold what the route returned, for example the `UserResponse` (username, email, display name) of a registration or a profile change, and the `scope` holds a user id. The rows are kept for `core.idempotency_retention_hours` (24) and deleted within the following hour by the core task `maintenance.idempotency_cleanup` (hourly at minute 23, batches of 1000, `FOR UPDATE SKIP LOCKED`, at most 100 batches per run; a run that stops at that cap logs `idempotency.cleanup_done` with `capped=true` at warning level and counts `idempotency_cleanup_capped_total`, see [monitoring.md](monitoring.md#example-queries)). Deleting an account later must also delete `scope = 'user:<id>'`; the anonymous row of its registration cannot be linked to the account and disappears with the retention.

## Schema: `outbox` and `inbox` (core)

The tables of the transactional outbox ([ADR 0024](adr/0024-transactional-outbox-and-inbox.md), [outbox.md](outbox.md)). The models are `OutboxMessage` and `InboxEntry` in `src/app/core/outbox/models.py`; importing `app.core` registers them.

`outbox`:

| Column | Type | Null | Notes |
|---|---|---|---|
| `id` | uuid | no | primary key (UUIDv7, so its order is the creation order); partial index `ix_outbox_unpublished` on `id` where `published_at IS NULL` for the relay's scan |
| `topic` | varchar(128) | no | `<module>.<event>`, declared in `Module.topics` |
| `payload` | jsonb | no | ids as strings, never personal data; the subscribed tasks get them as keyword arguments |
| `published_at` | timestamptz | yes | set by the relay when it sent the message; index `ix_outbox_published_at` for the cleanup |
| `created_at` | timestamptz | no | server default `now()` |
| `request_id` | varchar(128) | yes | the request that published the message (the log context's request id); the relay passes it to the task as a label |

`inbox`:

| Column | Type | Null | Notes |
|---|---|---|---|
| `consumer` | varchar(200) | no | the task name; primary key with `message_id` |
| `message_id` | uuid | no | the outbox message id |
| `processed_at` | timestamptz | no | server default `now()`; index `ix_inbox_processed_at` for the cleanup |

The daily task `maintenance.outbox_cleanup` deletes published outbox rows and inbox rows older than `core.outbox_retention_hours` (7 days), in batches of 1000. Neither table holds personal data.

## Schema: job tracking (core)

The tables of the job tracking ([ADR 0035](adr/0035-job-tracking-dead-letters-and-the-jobs-module.md), [redis.md → Job tracking](redis.md#job-tracking)). The models are in `src/app/core/jobs/models.py`; importing `app.core` registers them. They have no row-level security and no foreign key to a module's table (`resolved_by` and `actor_id` hold a user id without one). `app_rw` keeps the default privileges: the worker inserts, the `jobs` module updates and the cleanup deletes.

`job_runs`: one row per run of a task in a worker. Never the arguments and never an error message.

| Column | Type | Null | Notes |
|---|---|---|---|
| `id` | uuid | no | primary key (UUIDv7) |
| `task_id` | varchar(64) | no | taskiq's message id; every attempt of a message shares it; index `ix_job_runs_task_id` |
| `task_name` | varchar(200) | no | index `ix_job_runs_task_name_started_at` on `(task_name, started_at)` |
| `module` | varchar(64) | no | the module that defines the task, `core` for the core's own |
| `status` | varchar(32) | no | CHECK: `succeeded`, `retrying`, `failed`, `timed_out`, `skipped_disabled`, `skipped_paused`, `dead_lettered`; index `ix_job_runs_status` |
| `attempt` | smallint | no | 1 for the first run, 2 for the first retry |
| `delivery` | integer | yes | how often this attempt was delivered; empty when the count was not available |
| `outbox_message_id` | uuid | yes | the outbox message that caused the run |
| `request_id` | varchar(128) | yes | the request that caused the message |
| `dispatch_id` | uuid | yes | the admin's dispatch (replay, run now, manual start) that sent the message, from the label `job_dispatch_id`; no foreign key (both are deleted after 30 days); index `ix_job_runs_dispatch_id` |
| `worker_id` | varchar(200) | no | `<host>:<pid>:<suffix>` of the worker process |
| `started_at`, `finished_at` | timestamptz | no | index `ix_job_runs_started_at` for the cleanup and the time filter |
| `duration_ms` | integer | no | |
| `error_type` | varchar(128) | yes | the exception's class name |
| `summary` | jsonb | yes | the counts the task returned (`dict[str, int]`) |

`dead_letters`: a task message that failed for good, kept for a replay.

| Column | Type | Null | Notes |
|---|---|---|---|
| `id` | uuid | no | primary key (UUIDv7) |
| `task_id` | varchar(64) | no | index `ix_dead_letters_task_id` |
| `task_name` | varchar(200) | no | partial index `ix_dead_letters_open_task_name` on `task_name` where `status = 'open'`: the open count (the sidebar badge) and the bulk replay of one task |
| `kwargs` | jsonb | no | the message's keyword arguments: ids and primitives only. These can name users, which is why the retention covers open rows too |
| `labels` | jsonb | no | only `outbox_message_id`, `request_id` and `job_deadline` |
| `reason` | varchar(32) | no | CHECK: `failed`, `retries_exhausted`, `delivery_cap`, `expired` |
| `error_type` | varchar(128) | yes | |
| `attempts` | smallint | no | |
| `status` | varchar(16) | no | CHECK: `open` (server default), `replayed`, `discarded` |
| `resolved_by`, `resolved_at` | uuid, timestamptz | yes | the admin and the time of a replay or discard |
| `created_at`, `updated_at` | timestamptz | no | server default `now()`; index `ix_dead_letters_created_at` for the cleanup |

`job_dispatches`: the replays, "run now" requests and manual starts that the relay sends after the commit ([outbox.md → Admin dispatches](outbox.md#admin-dispatches)).

| Column | Type | Null | Notes |
|---|---|---|---|
| `id` | uuid | no | primary key (UUIDv7, so its order is the creation order); partial index `ix_job_dispatches_pending` on `id` where `dispatched_at IS NULL` for the relay's scan |
| `kind` | varchar(16) | no | CHECK: `replay`, `run_now`, `manual` |
| `task_name` | varchar(200) | no | |
| `kwargs`, `labels` | jsonb | no | the message to send; labels such as `outbox_message_id`, `request_id`, `job_force` |
| `actor_id` | uuid | yes | the admin; empty for the system |
| `dead_letter_id` | uuid | yes | foreign key to `dead_letters.id`, `ON DELETE SET NULL`, because the cleanup may delete the dead letter first; index `ix_job_dispatches_dead_letter_id` |
| `dispatched_at` | timestamptz | yes | set by the relay when it sent the message; index `ix_job_dispatches_dispatched_at` for the cleanup |
| `created_at` | timestamptz | no | server default `now()` |

`job_pauses`: a paused cron task, one row per task.

| Column | Type | Null | Notes |
|---|---|---|---|
| `task_name` | varchar(200) | no | primary key |
| `reason_category` | varchar(32) | no | CHECK: the reason categories of [audit.md → Reasons](audit.md#reasons) |
| `until` | timestamptz | yes | the pause ends on its own then; empty: until resumed |
| `actor_id` | uuid | yes | the admin who paused it |
| `created_at` | timestamptz | no | server default `now()`; a changed pause sets it again |

The daily task `maintenance.jobs_cleanup` (04:53 UTC) deletes `job_runs` and sent `job_dispatches` older than `core.job_run_retention_days` (30 days) and `dead_letters` older than `core.dead_letter_retention_days` (90 days), in batches of 1000 and at most 100 batches per table and run.

## Schema: runtime flags and settings (core)

The tables behind feature flags, kill switches and runtime settings ([ADR 0029](adr/0029-runtime-flags-settings-and-kill-switches.md), [runtime-config.md](runtime-config.md#tables)). The models are `FlagValue`, `FlagOverride` and `SettingValue` in `src/app/core/runtime/models.py`; importing `app.core` registers them. A row exists only while a value differs from its declaration.

`runtime_flags`:

| Column | Type | Null | Notes |
|---|---|---|---|
| `name` | varchar(128) | no | primary key; a flag declared in `Module.flags` or a kill switch `module.<name>.enabled` |
| `enabled` | boolean | no | the value for everyone without an override, and for anonymous callers while a rollout is set |
| `rollout_percent` | smallint | yes | CHECK `ck_runtime_flags_rollout_percent_range` (0 to 100); NULL for no rollout, always NULL on a kill switch |
| `created_at`, `updated_at` | timestamptz | no | server default `now()` |

`runtime_flag_overrides`:

| Column | Type | Null | Notes |
|---|---|---|---|
| `flag` | varchar(128) | no | primary key with `subject_type` and `subject_id` |
| `subject_type` | varchar(16) | no | CHECK `ck_runtime_flag_overrides_subjecttype`: `user`, `org`; index `ix_runtime_flag_overrides_subject` on (`subject_type`, `subject_id`) |
| `subject_id` | uuid | no | the user or organization id; no foreign key. The account deletion of roadmap M1.4 deletes a user's rows |
| `enabled` | boolean | no | |
| `created_at` | timestamptz | no | server default `now()` |

`runtime_settings`: `name` (varchar(128), primary key), `value` (jsonb, a scalar of the declared type), `created_at`, `updated_at`.

A user override holds a user id, which is personal data for as long as the account exists. Nothing else in the three tables refers to a person.

## Schema: `platform_role_assignments` (core)

The platform roles of users ([ADR 0022](adr/0022-permissions-platform-roles-and-declared-permissions.md), [permissions.md](permissions.md#platform-roles)). The model is `PlatformRoleAssignment` in `src/app/core/permissions/models.py`; importing `app.core` registers it. Primary key `pk_platform_role_assignments` (UUIDv7).

| Column | Type | Null | Notes |
|---|---|---|---|
| `user_id` | uuid | no | no foreign key: the core does not depend on the `users` table. Index `ix_platform_role_assignments_user_id_id` on (`user_id`, `id`) |
| `role` | varchar(32) | no | CHECK `ck_platform_role_assignments_platformrole`: `superadmin`, `admin`, `support` |
| `valid` | tstzrange | no | `[start, end)`; CHECK `ck_platform_role_assignments_valid_has_start` (`NOT lower_inf(valid)`); an open end lasts until revoked |
| `granted_by` | uuid | yes | the granting admin; NULL for the CLI |
| `grant_reason` | varchar(500) | yes | free text; may name people, so it is never copied into audit details |
| `revoked_at` | timestamptz | yes | set when revoked |
| `revoked_by` | uuid | yes | NULL for the CLI and for the admin panel |
| `revoke_reason` | varchar(500) | yes | |
| `created_at` | timestamptz | no | server default `now()` |

Rows are never deleted: the revision revokes `DELETE` and `TRUNCATE` on the table from `app_rw`; the application updates the revoke columns and the range. The table is the history, and the column holding a user id is personal data for as long as the account exists.

## Schema: organizations (module `organizations`)

The tables of the module `organizations` ([organizations.md](organizations.md#tables), [ADR 0023](adr/0023-organizations-roles-groups-and-resource-access.md)). The models are in `src/app/modules/organizations/models.py`; the revisions are `5643424e95fc` (the first four tables), `8f79f00593bc` (`invitations`), `003b23b151c8` (custom roles: `org_role_permissions`, `org_role_changes`, the unique role names, `org_role_permission_names()`) and `a279fa6b3df4` (groups: `org_groups`, `org_group_members`, the principal type `group`). Primary keys are UUIDv7. Enum columns are checked VARCHARs ([ADR 0012](adr/0012-schema-conventions-uuidv7-value-enums-usernames.md)).

`organizations` (no RLS): `name` (varchar(100), CHECK `ck_organizations_name_not_blank`), `created_by` (uuid, foreign key to `users` `ON DELETE RESTRICT`, index `ix_organizations_created_by`), `created_at`, `updated_at`.

`memberships` (no RLS; history, no `DELETE`/`TRUNCATE` for `app_rw`):

| Column | Type | Null | Notes |
|---|---|---|---|
| `org_id` | uuid | no | foreign key to `organizations` `ON DELETE CASCADE` |
| `user_id` | uuid | no | foreign key to `users` `ON DELETE RESTRICT` |
| `valid` | tstzrange | no | `[start, end)`; CHECK `ck_memberships_valid_has_start`; an open end lasts until the user leaves or is removed |
| `ended_at`, `ended_by`, `end_reason` | timestamptz, uuid, varchar(500) | yes | filled when the membership ends |
| `created_at` | timestamptz | no | server default `now()` |

Indexes: `ix_memberships_user_id_id` on (`user_id`, `id`), `ix_memberships_org_id_id` on (`org_id`, `id`).

`org_roles` (RLS policy `org_roles_org_isolation`):

| Column | Type | Null | Notes |
|---|---|---|---|
| `org_id` | uuid | no | foreign key to `organizations` `ON DELETE CASCADE`; index `ix_org_roles_org_id` |
| `builtin_key` | varchar(16) | yes | CHECK `ck_org_roles_orgrole`: `owner`, `admin`, `member`, `guest`; empty for custom roles. Partial unique index `uq_org_roles_org_id_builtin_key` on (`org_id`, `builtin_key`) where it is set |
| `name`, `description` | varchar(100), varchar(500) | no, yes | |
| `max_holders` | integer | yes | CHECK `ck_org_roles_max_holders_positive`; empty is unlimited; custom roles only |
| `deleted_at` | timestamptz | yes | soft delete of a custom role |
| `created_at` | timestamptz | no | server default `now()` |

A partial unique index `uq_org_roles_org_id_lower_name` on (`org_id`, `lower(name)`) where `deleted_at IS NULL` makes names unique per organization regardless of case; the default rows count, so a custom role cannot be named `admin`.

`org_role_permissions` (RLS policy `org_role_permissions_org_isolation`; `app_rw` deletes rows when a custom role is edited):

| Column | Type | Null | Notes |
|---|---|---|---|
| `org_id` | uuid | no | foreign key to `organizations` `ON DELETE CASCADE`; index `ix_org_role_permissions_org_id` |
| `role_id` | uuid | no | foreign key to `org_roles` `ON DELETE CASCADE`; unique index `uq_org_role_permissions_role_id_permission` on (`role_id`, `permission`) |
| `permission` | varchar(128) | no | a ticked organization permission; implications are not stored. Index `ix_org_role_permissions_permission` (the stored-name report and the rename helper) |
| `created_at` | timestamptz | no | server default `now()` |

`org_role_changes` (RLS policy `org_role_changes_org_isolation`; history, no `UPDATE`, `DELETE` or `TRUNCATE` for `app_rw`):

| Column | Type | Null | Notes |
|---|---|---|---|
| `org_id` | uuid | no | foreign key to `organizations` `ON DELETE CASCADE`; index `ix_org_role_changes_org_id` |
| `role_id` | uuid | no | foreign key to `org_roles` `ON DELETE CASCADE`; index `ix_org_role_changes_role_id_id` on (`role_id`, `id`) |
| `action` | varchar(16) | no | CHECK `ck_org_role_changes_rolechangeaction`: `created`, `updated`, `deleted` |
| `changed_by` | uuid | no | the member who changed it; no foreign key, like `granted_by` |
| `diff` | jsonb | no | `{field: [old, new]}` for `name`, `description`, `max_holders` (and `deleted_at`), and the sorted lists `permissions_added`, `permissions_removed` |
| `reason` | varchar(500) | yes | free text; never copied into audit details |
| `created_at` | timestamptz | no | server default `now()` |

`org_role_permission_names()` returns the distinct `permission` values across every organization, for the startup report ([organizations.md](organizations.md#stored-names-the-registry-no-longer-knows)): `SECURITY DEFINER`, owned by `app_owner`, `search_path = pg_catalog, pg_temp`, `EXECUTE` for `app_rw` only.

`org_role_assignments` (RLS policy `org_role_assignments_org_isolation`; history, no `DELETE`/`TRUNCATE` for `app_rw`):

| Column | Type | Null | Notes |
|---|---|---|---|
| `org_id` | uuid | no | foreign key to `organizations` `ON DELETE CASCADE` |
| `role_id` | uuid | no | foreign key to `org_roles` `ON DELETE CASCADE`; index `ix_org_role_assignments_role_id` |
| `principal_type` | varchar(16) | no | CHECK `ck_org_role_assignments_principaltype`: `user`, `group` |
| `principal_id` | uuid | no | a user id for `user`, a group id for `group`; no foreign key, because the type decides the table. Index `ix_org_role_assignments_principal` on (`org_id`, `principal_type`, `principal_id`) |
| `valid` | tstzrange | no | `[start, end)`; CHECK `ck_org_role_assignments_valid_has_start` |
| `granted_by`, `grant_reason` | uuid, varchar(500) | yes | |
| `revoked_at`, `revoked_by`, `revoke_reason` | timestamptz, uuid, varchar(500) | yes | filled when revoked |
| `created_at` | timestamptz | no | server default `now()` |

`org_groups` (RLS policy `org_groups_org_isolation`; soft deleted, no `DELETE`/`TRUNCATE` for `app_rw`): `org_id` (uuid, foreign key to `organizations` `ON DELETE CASCADE`, index `ix_org_groups_org_id_id` on (`org_id`, `id`)), `name` (varchar(100)), `description` (varchar(500), nullable), `deleted_at` (timestamptz, nullable), `created_at`, `updated_at`. A partial unique index `uq_org_groups_org_id_lower_name` on (`org_id`, `lower(name)`) where `deleted_at IS NULL`.

`org_group_members` (RLS policy `org_group_members_org_isolation`; history, no `DELETE`/`TRUNCATE` for `app_rw`):

| Column | Type | Null | Notes |
|---|---|---|---|
| `org_id` | uuid | no | foreign key to `organizations` `ON DELETE CASCADE`; index `ix_org_group_members_org_id_user_id` on (`org_id`, `user_id`) for the resolution |
| `group_id` | uuid | no | foreign key to `org_groups` `ON DELETE CASCADE`; index `ix_org_group_members_group_id_id` on (`group_id`, `id`) |
| `user_id` | uuid | no | foreign key to `users` `ON DELETE RESTRICT`; index `ix_org_group_members_user_id` |
| `valid` | tstzrange | no | `[start, end)`; CHECK `ck_org_group_members_valid_has_start` |
| `added_by` | uuid | yes | |
| `removed_at`, `removed_by`, `remove_reason` | timestamptz, uuid, varchar(500) | yes | filled when removed; `remove_reason` is `membership_ended` or `group_deleted` when the system removed it |
| `created_at` | timestamptz | no | server default `now()` |

The columns that hold a user id are personal data for as long as the account exists. The downgrade of `5643424e95fc` drops the first four tables with every organization, membership and role; the downgrade of `a279fa6b3df4` drops the group tables and deletes the role assignments to groups; the downgrade of `003b23b151c8` drops the ticked permissions and the role history.

`invitations` (no RLS; `app_rw` keeps `DELETE`, the cleanup removes rows 30 days after they stopped being usable, [organizations.md](organizations.md#cleanup)):

| Column | Type | Null | Notes |
|---|---|---|---|
| `org_id` | uuid | no | foreign key to `organizations` `ON DELETE CASCADE`; index `ix_invitations_org_id_id` on (`org_id`, `id`) |
| `email` | varchar(255) | no | lower case, as `users.email`; index `ix_invitations_email` |
| `role_id` | uuid | no | foreign key to `org_roles` `ON DELETE CASCADE`; index `ix_invitations_role_id` |
| `invited_by` | uuid | yes | foreign key to `users` `ON DELETE SET NULL`; index `ix_invitations_invited_by` |
| `token_hash` | varchar(64) | no | SHA-256 of the mailed token; the worker replaces it per mail; index `ix_invitations_token_hash` |
| `expires_at` | timestamptz | no | index `ix_invitations_expires_at` |
| `ended_at`, `ended_by` | timestamptz, uuid | yes | `ended_by` has no foreign key: the actor can be the invited user |
| `end_reason` | varchar(16) | yes | CHECK `ck_invitations_invitationendreason`: `accepted`, `declined`, `revoked`, `superseded`; CHECK `ck_invitations_ended_with_reason`: `ended_at` and `end_reason` are both set or both empty |
| `accepted_user_id` | uuid | yes | foreign key to `users` `ON DELETE RESTRICT`; index `ix_invitations_accepted_user_id` |
| `created_at` | timestamptz | no | server default `now()` |

A partial unique index `uq_invitations_org_id_email_open` on (`org_id`, `email`) where `ended_at IS NULL` allows one invitation per address and organization that has not ended.

## Revisions

| Revision | Message |
|---|---|
| `b799370af501` | baseline: the complete schema of `users` and `auth` |
| `57d93cf19427` | add `users.password_changed_at` (nullable, no backfill, no table rewrite) |
| `a575b88f3e52` | add `idempotency_keys` (a new table; no lock on existing tables) |
| `668c82d91fef` | move `password_credentials.must_change` to `users.password_change_required` (constant default, no table rewrite; data copied both ways; ACCESS EXCLUSIVE on `users` and `password_credentials` until the revision commits) |
| `9aa625ed85af` | add `sessions.replaced_by_id` (nullable) and the audit event `refresh_reuse_tolerated` (CHECK added `NOT VALID`, validated under SHARE UPDATE EXCLUSIVE); the downgrade turns `superseded` back into `rotated` |
| `4e1f5d3a3e49` | grant `app_rw` and `app_ro` access to the existing tables and, as default privileges, to every later one ([Roles](#roles)); needs the roles |
| `a88f0eec0caa` | add the core tables `outbox` and `inbox` (new tables; no lock on existing tables) |
| `c3d81f0b6a27` | add the audit trail (`audit_events`, `audit_subjects`, `audit_event_pii`, `audit_checkpoints`, the `audit_*` functions, the revokes for `app_rw`) and `users.lock_notice_sent_at`; drop `auth_audit_log` with its rows (development data only, [roadmap section 4](roadmap.md#4-m0-foundation)); the downgrade restores it empty |
| `391827d7d636` | add the core tables `runtime_flags`, `runtime_flag_overrides` and `runtime_settings` (new tables; no lock on existing tables) |
| `ecf8e367073d` | add `mfa_methods`, `mfa_recovery_codes`, `login_challenges` and `sessions.amr` (constant default `{pwd}`, no table rewrite; the new foreign keys lock `users` briefly, so `lock_timeout` 5 s); the downgrade drops the tables with their rows |
| `148ec454556e` | add the core table `platform_role_assignments` (a new table; no lock on existing tables) and revoke `DELETE` and `TRUNCATE` on it from `app_rw`; the downgrade drops the table with every platform role and its history |
| `5643424e95fc` | add `organizations`, `memberships`, `org_roles` and `org_role_assignments`, the row-level security policies of the last two and the revoke of `DELETE` and `TRUNCATE` on `memberships` and `org_role_assignments` from `app_rw` ([Row-level security](#row-level-security)); the foreign keys to `users` lock it briefly, so `lock_timeout` 5 s; the downgrade drops the tables with every organization, membership and role |
| `8f79f00593bc` | add `invitations` with its indexes and the partial unique index of the open invitation (a new table, no policy, `DELETE` stays granted); the foreign keys to `users`, `organizations` and `org_roles` lock them briefly, so `lock_timeout` 5 s; the downgrade drops the table with its rows |
| `385cfe40d0f8` | add the partial index `ix_sessions_user_id_family_id_active` on `sessions (user_id, family_id) WHERE is_revoked = false`, built `CONCURRENTLY` in an `autocommit_block()` (SHARE UPDATE EXCLUSIVE, writes go on; the connection's `lock_timeout` of 5 s bounds the waits, and a failed build's invalid index is dropped first on the next run); the downgrade drops it the same way |
| `003b23b151c8` | add `org_role_permissions` and `org_role_changes` with their row-level security policies, revoke `UPDATE`, `DELETE` and `TRUNCATE` on `org_role_changes` from `app_rw`, add `uq_org_roles_org_id_lower_name` (SHARE lock on the small `org_roles`, `lock_timeout` 5 s) and the `SECURITY DEFINER` function `org_role_permission_names()` (`EXECUTE` for `app_rw` only); the downgrade drops the function, the index and both tables with their rows |
| `a279fa6b3df4` | add `org_groups` and `org_group_members` with their policies and the revoke of `DELETE` and `TRUNCATE` from `app_rw`; the principal type `group` on `org_role_assignments` (CHECK added `NOT VALID`, validated under SHARE UPDATE EXCLUSIVE); the downgrade drops the group tables, deletes the role assignments to groups and restores the old CHECK |
| `9d8a2544c68c` | add `login_challenges.login_method` (nullable, no table rewrite) with its CHECK added `NOT VALID` and validated in its own transaction; `lock_timeout` 5 s |
| `f443be92b8a4` | add `audience` to `sessions` and `login_challenges` (constant default `user`, no table rewrite) and `sessions.auth_time` (nullable, then the default `now()`, all under one short ACCESS EXCLUSIVE lock in lock order, `lock_timeout` 5 s); in autocommit: the CHECKs validated, `auth_time` backfilled in batches of 2,000 with the family's first `created_at`, then NOT NULL through a validated CHECK (no table scan under the lock). Re-runnable after a partial run. The downgrade deletes admin login challenges, revokes live admin sessions (`admin_sessions_removed`) and drops the columns |
| `993d23dba3cf` | add `audit_event_pii.reason` (nullable, no default: a catalogue change under a short ACCESS EXCLUSIVE lock, `lock_timeout` 5 s); `app_rw` keeps its table-level `INSERT`; `audit_purge_pii` and `audit_forget_subject` delete whole rows, so the text goes with them unchanged; the downgrade drops the column and its texts |
| `eb55e39f436b` | add the core tables `job_runs`, `dead_letters`, `job_dispatches` and `job_pauses` (new tables; `app_rw` keeps the default privileges) and the nullable column `outbox.request_id` (no default, a catalogue change under a short ACCESS EXCLUSIVE lock, `lock_timeout` 5 s); the downgrade drops the four tables with their run history, dead letters, pending dispatches and pauses, and the column |

On 2026-11-22 this baseline replaced the revisions `37a0d49f8bbc`, `8b82d1b725c0` and `14e82733e84f`; no data existed on any of them. A local database created before that is still stamped with a deleted revision, and Alembic stops with "Can't locate revision". Recreate it; never `alembic stamp` it onto the baseline, because its schema differs from the baseline's (enum types, constraint names, columns) and `stamp` changes only the version row:

```bash
docker compose -f compose.dev.yaml down -v
docker compose -f compose.dev.yaml up -d --wait
uv run python -m app.cli --env dev db setup
```

Against a natively installed PostgreSQL (for example the Windows service `postgresql-x64-18`) there is no volume to delete: drop the database instead, then let `db setup` create it again. This deletes all its data. Adjust the database name to your `DB_NAME`; `db setup` asks for your superuser's password:

```bash
psql -U postgres -h localhost -d postgres -c "DROP DATABASE api WITH (FORCE);"
uv run python -m app.cli --env dev db setup
```

From now on applied migrations are never edited (see [Migrations](#migrations)).

## The db commands

`python -m app.cli [--env dev|test|prod|unittest] db <command>` sets up and checks a database. `--env` sets `ENVIRONMENT` for the run, like `run.py dev`; without it the CLI takes `ENVIRONMENT` from the process and refuses to start when it is not set. The `DB_*` variables come from the environment, then `.env.local` with `ENVIRONMENT=dev` only, then the Docker secret (`database_settings()`); the commands build no application settings, so they need no application secrets. Each prints the environment and the target URL with a masked password before it starts; there is no confirmation prompt.

| Command | Connects as | Does |
|---|---|---|
| `db bootstrap [--superuser NAME]` | the superuser (default `postgres`) on the database `postgres` | creates the [roles](#roles) or sets their passwords and settings, creates the database when it is missing, hands the database and `public` to `app_owner`; refuses the public dev passwords outside `dev` and `unittest` |
| `db migrate [--to REV]` | `app_owner` | `alembic upgrade` to `head` or `REV` with `alembic.ini` from the working directory |
| `db check` | each role, then `app_owner` | read only: every role logs in, no role is superuser or bypasses RLS, the role settings, the owners of database and `public`, `USAGE` on `public`, and the revision against the head. Prints one `OK` or `FAIL` line per check; exit code 1 when one fails |
| `db setup [--superuser NAME]` | both | `bootstrap`, then `migrate` to `head`; the one command for a new machine |

```bash
uv run python -m app.cli --env dev db setup     # fresh dev database; asks for the superuser's password
uv run python -m app.cli --env dev db migrate   # after pulling new revisions
uv run python -m app.cli --env dev db check
PGPASSWORD=... uv run python -m app.cli --env prod db bootstrap --superuser admin   # no prompt (Ansible, CI)
```

The superuser's password is never stored in a file of this repository and never passed as an argument (shell history, process list): libpq reads `PGPASSWORD` or `~/.pgpass`, and on a terminal the command asks.

Exit codes: 0 success, 1 a failed check or a database error (one line on stderr, no traceback), 2 a usage or configuration error (an empty password, a public password outside dev, an invalid `DB_PORT`). Run the CLI from `backend/`, like Alembic. Creating revisions, downgrades and `alembic check` stay with Alembic itself (next section).

## Migrations

Alembic's `env.py` imports `app.modules`, so `Base.metadata` holds every table of every registered module. It connects as the schema owner `app_owner` ([Roles](#roles)) with `DB_HOST`, `DB_PORT`, `DB_NAME` and `DB_OWNER_PASSWORD`, and builds no application settings, so a migration job needs no application secrets. Each variable comes from the environment, then, with `ENVIRONMENT=dev` only, from `.env.local`, then from the Docker secret in `/run/secrets` (`database_settings()` in `app.core.config`). Without `ENVIRONMENT=dev` the file is never read. The log line `Using postgresql+psycopg://app_owner:***@localhost:5432/api` names the target.

| Task | Command |
|---|---|
| Apply all migrations | `uv run python -m app.cli --env dev db migrate` (or `uv run alembic upgrade head`) |
| Create a revision after a model change | `uv run alembic revision --autogenerate -m "add_x"` |
| Roll back one revision | `uv run alembic downgrade -1` |
| Show the current revision | `uv run alembic current` |
| Compare models and database | `uv run alembic check` |

Each command needs the `DB_*` variables in the environment, as Docker secrets, or `ENVIRONMENT=dev` and a `.env.local` that defines them; unset, the public dev defaults apply. The application role never migrates: it has no DDL rights.

- File names follow `alembic.ini`: `YYYYMMDD_HHMM_<revision>_<slug>.py`, timestamps in UTC.
- After writing a revision, the post-write hooks in `alembic.ini` run ruff `--fix` and `ruff format` on it. Read the file anyway: autogenerate is a draft.
- Autogenerate does not see row-level security: enable it and write the policy by hand ([Row-level security](#row-level-security)).
- Never edit an applied migration. The downgrade must work; the example in [modules.md](modules.md#step-11-the-migration) shows the full sequence.
- Prefer expand and contract for data migrations. New tables follow the [Model conventions](#model-conventions).
- Constraint names come from the naming convention. Autogenerate writes them with `op.f(...)`; keep them spelled out, so replaying a revision never depends on the convention. Write a `value_enum` column as `sa.String(length=64)` plus an explicit `sa.CheckConstraint(..., name=op.f("ck_<table>_<name>"))`, as the baseline does.
- `uv run pytest tests/integration/core/test_migrations.py` runs every revision up, down to base and up again in a throwaway database, then `alembic check`, and compares the enum CHECK constraints with the models.
- Each revision runs in its own transaction (`transaction_per_migration` in `env.py`), so its locks end when it commits, not at the end of the whole run. The migration connection sets `lock_timeout` to 5 s, and a revision that changes existing tables starts with `SET LOCAL lock_timeout = '5s'`: a migration that waits behind a long request gives up instead of making every request queue behind it. The run then stops at the last committed revision; run it again. Take the locks of a revision in the application's order (`users` before `sessions` before `password_credentials`), with `LOCK TABLE` first where a revision touches several tables.
- A run holds the session-level advisory lock `MIGRATION_LOCK_KEY` (`app.core.database`) from start to end, on its own direct connection (never through PgBouncer, which does not keep session locks). A second run started in parallel waits up to 10 minutes for it, then finds nothing left to do. `lock_timeout` also bounds an advisory-lock wait, so `env.py` raises it to 10 minutes for that one statement (`tests/integration/core/test_migrations.py` proves both).
- Apply migrations to your local database only. The Swarm stack has a one-shot `migrate` service that runs `alembic upgrade head`; the application never migrates at startup. Because of the lock timeout that service needs a restart policy that retries a failed run (deploy round); the migration lock makes a retry safe.

## Inspecting the dev database

```bash
docker compose -f compose.dev.yaml exec postgres psql -U postgres -d api -c '\dt'
docker compose -f compose.dev.yaml exec postgres psql -U postgres -d api -c '\d users'
```

These are the public development credentials of `compose.dev.yaml`. There is no backup tooling in this repository; backups belong to the deployment.

## Related

- [modules.md](modules.md): a model and its migration, step by step.
- [organizations.md](organizations.md): the organization tables and how a route is bound to an organization.
