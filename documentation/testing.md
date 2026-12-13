# Testing

How the test suite is organised, how to run it and how to write tests for a module. Form: reference and how-to. The decision is [ADR 0007](adr/0007-test-split-unit-integration.md); the rules are in [AGENTS.md → Testing](../AGENTS.md#testing). A module's complete example tests are in [modules.md](modules.md#step-12-the-tests).

## Two suites

| Suite | Folder | Needs | Rule |
|---|---|---|---|
| Unit | `tests/unit/{core,modules/<name>}` | nothing | The code under test needs no database and no Redis |
| Integration | `tests/integration/{core,contract,modules/<name>,admin}` | a running Docker daemon | `TestClient` against real Postgres and Redis (Testcontainers) |

`tests/conftest.py` marks every test `unit` or `integration` by its folder and stops the run for a test outside both folders. There is no backend end-to-end folder: frontend Playwright covers the journeys. Do not test third-party libraries; guard our own configuration of them.

## Running tests

Run from `backend/`.

```bash
uv run pytest                                   # everything, with the coverage gate; needs Docker; only on the user's order
uv run pytest tests/unit --no-cov               # fast loop, no Docker
uv run pytest tests/integration/modules/users/test_me.py::TestGetMe -x
uv run pytest tests/integration -k "refresh" -x
```

- `pyproject.toml` sets `addopts = "-v -ra --tb=short --cov=app --cov-report=term-missing -n 4 --dist worksteal"`. A unit-only run cannot reach the coverage threshold, so pass `--no-cov` for it.
- Four pytest-xdist workers run the tests in parallel; each starts its own Postgres and Redis containers (see [Environment of the tests](#environment-of-the-tests)). `-n 0` runs everything in one process, for example to debug one test with `pdb`. pytest-randomly passes its seed to the workers, so `--randomly-seed=<n>` still repeats an order.
- The full run takes 20 to 30 minutes locally (Docker Desktop on Windows) and runs once at the end of a change, only when the owner orders it (owner decision of 2026-12-13; [AGENTS.md → Boundaries](../AGENTS.md#boundaries)). Until then: lint, types, the unit tests and the integration files the change touched.
- The threshold is `fail_under` in `[tool.coverage.report]` (branch coverage; the value is in `pyproject.toml`). It applies to the full run. Do not lower it to make a change pass.
- To prove the unit suite needs no Docker: `DOCKER_HOST=tcp://127.0.0.1:1 uv run pytest tests/unit --no-cov` (bash). On 2026-11-22 this ran green.
- Warnings are errors: `filterwarnings` turns `DeprecationWarning`, `PendingDeprecationWarning`, `RuntimeWarning` and the FastAPI and Starlette deprecation warnings into failures, with one documented exception. Fix a new warning or list it in `pyproject.toml` with a reason and an exit condition.
- Test files are named for the behaviour they cover, not for a review finding.

## Environment of the tests

`tests/conftest.py` runs before the first `app` import:

- It sets `ENVIRONMENT=unittest` and `ADMIN_ENABLED=true`. `unittest` never reads `.env.local`.
- It points `DB_HOST`/`DB_PORT`, `CACHE_HOST`/`CACHE_PORT` and the `TASKIQ_*_URL` values at a closed port (`127.0.0.1:1`), so nothing imported early can reach your own Postgres or Redis. Unit tests keep these addresses for the whole run.

The integration fixtures start the containers once per session and wire the real addresses:

| Fixture | Scope | What it does |
|---|---|---|
| `postgres_container`, `redis_container` | session | Testcontainers with the images pinned in `tests/helpers.py` (the same as `compose.dev.yaml`; `test_dev_compose_parity.py` fails when they drift), one pair per pytest-xdist worker, named `testing-postgres-<worker>` and `testing-redis-<worker>` (`gw0`, `gw1`, ...; `main` with `-n 0`); only one integration run at a time, and a killed run leaves its containers behind (`docker rm -f` them before the next run). The Postgres container gets its roles from `bootstrap` (`app.cli.db`), the function behind `python -m app.cli db bootstrap`, with the password `<role>-pw` (`container_database_settings` in `tests/helpers.py`) |
| `test_environment` | session, autouse | points the settings at the containers (`DB_HOST`, `DB_PORT`, `DB_NAME` and the three role passwords from `container_database` in `tests/helpers.py`), clears the settings cache. The app under test therefore has the deployment's rights, and a missing grant fails a test |
| `sync_engine`, `migrated_db` | session | schema from **Alembic** as the owner (`upgrade head`, no `create_all`), as a deployment creates it. `sync_engine` and the `db` helper connect as the owner, so a test may prepare any row and `clean_db` may truncate |
| `rw_engine`, `superuser_engine` | session | the application role (tests of its rights) and the container's superuser (creating a scratch database) |
| `clean_db`, `flush_redis` | function, autouse | `TRUNCATE` of every application table and `FLUSHALL`, **before** each test; the `FLUSHALL` also resets every rate-limit count, so the limits stay on in the suite |
| `app`, `client` | function | a fresh app; a `TestClient` with its own cookie jar; tasks run in-process; a failed task fails the test |
| `redis_broker_client` | function | tasks stay in the Redis stream; no worker runs |
| `captured_emails` | function | replaces the mailer and records every sent mail |
| `db` | function | the `Db` SQL helper |

Unit fixtures: `settings_factory` builds `Settings` for a test (`unittest`, no admin; `settings_factory(APP_NAME="x")`) and `fresh_settings` clears the settings cache around a test.

Database tests use the sync `TestClient` and one sync psycopg engine for fixtures and assertions, never `asyncio.run` with the app's engine. On Windows, event loops are created through `LOOP_FACTORY` (a `SelectorEventLoop`) because psycopg cannot use the `ProactorEventLoop`.

## Tasks in tests

The `app` fixture replaces the broker with taskiq's `InMemoryBroker` plus the worker's database hooks, and adds `RelayAfterRequest` (`tests/helpers.py`): after each request the real relay code sends the request's outbox messages, so the subscribed task runs before the TestClient call returns, against the test database, and `captured_emails` sees the mail. `run_task(client, task, *args)` runs a task outside a request (without an outbox message id, so the inbox never skips it). A task that raises fails the test at teardown, and so does a relay round that failed unless the test expected it.

- `break_broker(client)` makes every send fail, like a Redis outage; the function it returns repairs the broker and returns the relay errors of the outage.
- `relay_now(app)` runs the relay by hand (with `call_in_app`); `unpublished_topics(db)` lists the messages not sent yet.

Tests of the Redis transport (stream entries, retry schedules, "no personal data in Redis") use `redis_broker_client`; its relay sends into the real stream, where the messages stay because no worker runs.

## Helpers

Use the helpers in `tests/helpers.py`; add a shared helper there instead of copying one into a test module.

| Group | Helpers |
|---|---|
| HTTP flows | `register`, `register_ok`, `login`, `register_and_login`, `bearer`, `login_tokens`, `refresh_with`, `change_password`, `change_email`, `verify_email`, `request_reset`, `reset_password` |
| Database | `Db` (`rows`, `one`, `scalar`, `execute`), `user_id_of`, `active_session_count`, `audit_count` |
| Mail | `CapturedEmails` (`to`, `of_kind`, `latest_token`) |
| Tasks | `run_task`, `call_in_app`, `run_async` |
| Logs | `log_events`, `log_text` |
| Redis | `redis_from_env`, `redis_keys`, `redis_dump`, `assert_nothing_personal_in_redis` |
| Admin | `admin_login`, `run_action` |
| Concurrency | `run_parallel` (threads released by a barrier) |
| Idempotency keys | `new_idempotency_key`, `keyed` (adds `Idempotency-Key`), `assert_replayed`, `idempotency_rows` |
| Settings, tokens | `build_settings`, `forge_access_token`, `jwt_secret` |
| Runtime flags | `reset_runtime` (puts the process's flags and settings back after a unit test; [runtime-config.md](runtime-config.md#tests)) |

## What each endpoint test covers

Every new endpoint gets a happy path, a validation error, an auth failure (missing, invalid, expired token), a not-found or conflict case and one test that proves the side effect (an audit event, an email, a cache invalidation). Every test must fail without the change it covers: break the code once and watch the test fail. Keep the suite deterministic: no sleeps, no real network; `time-machine` moves the clock where a test needs time.

## OpenAPI snapshot

`tests/unit/core/openapi_snapshot.json` is the committed API contract. The test compares the generated document with it exactly. After an intended contract change:

```bash
UPDATE_OPENAPI_SNAPSHOT=1 uv run pytest tests/unit/core/test_openapi_contract.py
```

Review the diff of the snapshot before you commit it.

A new module changes the snapshot, because it adds paths and schemas to the contract. It is the only core test file a module changes ([modules.md](modules.md#step-13-regenerate-the-openapi-snapshot)).

## Module contents

The core tests know no module by name. They read the expected tables and tasks from `MODULES`, with two helpers from `tests/helpers.py`:

- `module_tables(module)`: the tables that `module.models` defines (mapped classes and top-level `Table` objects).
- `declared_tasks(module.tasks)`: the tasks defined in that file, not imported into it.

`tests/unit/core/test_model_registry.py` checks that importing `app.modules` (as Alembic does, without `ENVIRONMENT`) registers exactly those tables and that no table exists outside a registered module. `tests/unit/core/test_taskiq_and_logging.py` checks that the worker serves exactly the core's heartbeat plus the declared tasks, each name once, and that the scheduler finds every `schedule` label.

The concrete names live in each module's tests: `tests/unit/modules/users/test_module_contents.py` and `tests/unit/modules/auth/test_module_contents.py`. Task names are pinned there because queued messages carry them.

## The `.env` template

`tests/unit/core/test_env_template.py` copies `.env` to `.env.local` in a temporary directory, removes every settings variable from the test environment and builds the app with `ENVIRONMENT=dev`. It also checks that the copy changes no setting: an empty `KEY=` would be an empty string instead of "unset", and a fixed value would go stale. A new setting therefore goes into the template with its default, or commented out.

## Generated tests

### Contract fuzzing (Schemathesis)

`tests/integration/contract/test_openapi_fuzz.py` loads the committed snapshot (`tests/unit/core/openapi_snapshot.json`) and generates requests for every operation, valid ones and invalid ones. Each request goes through the suite's own `client`, signed in as one user per operation and with rate limits off (`without_rate_limits`), so the app runs exactly as in the other integration tests. Schemathesis only judges the answer:

| Check | Fails when |
|---|---|
| `not_a_server_error` | the answer is a 5xx |
| `status_code_conformance` | the status code is not documented for the operation |
| `content_type_conformance`, `response_headers_conformance` | the content type or a documented header differs from the contract |
| `response_schema_conformance` | the body does not match its schema |
| `negative_data_rejection` | a request that violates the schema is not rejected with a 4xx |

Checks that send requests of their own (`ignored_auth`, `unsupported_method`) would bypass the client and are not used. A failure prints the request as a `curl` command and the Hypothesis blob that reproduces it. A new module's routes are fuzzed as soon as they are in the snapshot.

### Property tests (Hypothesis)

The pure security helpers have property tests next to their example tests: cursors (`test_pagination.py`), access tokens (`test_access_token_properties.py`), idempotency keys and fingerprints (`test_idempotency.py`), TOTP, secret encryption and recovery codes (`tests/unit/modules/users/test_mfa_primitives.py`). Write one when a function has a rule that holds for every input (a round trip, "never raises", "the same for every spelling"); keep the example tests for the cases a reader should see.

`tests/conftest.py` registers the profiles; `HYPOTHESIS_PROFILE` selects one:

| Profile | Examples | Used by |
|---|---|---|
| `dev` (default) | 100 | local runs; failing examples are kept in `.hypothesis/` and tried first next time |
| `ci` | 100 | `ci.yml`; no example database, prints the `@reproduce_failure` blob, no deadline |
| `thorough` | 1000 | `weekly.yml` |
| `mutation` | 100, the same on every run | mutmut |

The number of examples per operation of the contract fuzzing follows the profile too.

## Migrations

`tests/integration/core/test_migrations.py` runs, each on a fresh scratch database, its own round trip and schema comparisons and pytest-alembic's four built-in checks: one head (`test_single_head_revision`), every revision upgrades on its own (`test_upgrade`), the models match the migrated schema (`test_model_definitions_match_ddl`), and every revision downgrades step by step (`test_up_down_consistency`). The plugin's fixtures `alembic_config` and `alembic_engine` are defined in that file; `alembic/env.py` connects by itself through `DB_NAME`, which `scratch_db` points at the scratch database.

`test_every_downgrade_restores_the_schema_before_its_upgrade` upgrades and downgrades each revision once and compares the catalog before and after: relations and their privileges, columns with type, nullability and default, constraints with their definitions, indexes, triggers, functions, types, default privileges and extensions. A downgrade that leaves a column, an index or a grant behind fails it, which neither the round trip nor `test_up_down_consistency` notices. It replaces pytest-alembic's experimental `test_downgrade_leaves_no_trace`, which runs all revisions inside one transaction and so cannot run a revision with an `autocommit_block()`.

## Order and timeouts

- **Random order.** pytest-randomly shuffles the tests (modules, classes, functions) on every run and prints the seed in the header (`Using --randomly-seed=...`). Reproduce an order with `--randomly-seed=<n>` (or `--randomly-seed=last`); switch it off for a debugging session with `-p no:randomly`. A test that fails only in some orders depends on another test's state: fix the test, do not pin the order.
- **Timeout.** `timeout` in `[tool.pytest.ini_options]` fails a test that runs longer, set-up included (the first integration test starts the containers). The weekly run raises it with `-o timeout=1800` for its larger example counts.

## Mutation testing

mutmut changes one spot of the code at a time (a `<` to `<=`, a constant, a removed call) and runs the tests that reach it. A mutant that survives is a change no test noticed. `[tool.mutmut]` in `pyproject.toml` sets the scope:

- **Code:** the security building blocks (`core/security.py`, `core/csrf.py`, `core/rate_limiting.py`, `core/pagination.py`, `core/idempotency/guard.py`, `users/service/mfa.py`, `auth/service/`), and of those only the lines the selected tests execute (`mutate_only_covered_lines`).
- **Tests:** the unit tests of these files. Every mutant runs in a process of its own, and an integration test would start its own containers in each. The architecture tests that parse the source (`test_import_direction.py`, `test_module_layout.py`) would read mutmut's rewritten copy, so they are not selected either.

```bash
HYPOTHESIS_PROFILE=mutation uv run --group mutation mutmut run   # Windows (spawn) and Linux (fork)
uv run --group mutation mutmut results                           # the surviving mutants
uv run --group mutation mutmut show <mutant>                     # the diff of one
```

The weekly CI job writes the surviving mutants to the job summary; it does not fail on them. For each survivor, add the assertion that kills it, or accept it when the change cannot matter (logging, an equivalent mutant).

## Continuous integration

GitHub Actions ([ADR 0033](adr/0033-ci-on-github-actions-and-test-tooling.md)):

| Workflow | When | Jobs |
|---|---|---|
| `.github/workflows/ci.yml` | every pull request, every push to `master`, by hand | `uv lock --check`, ruff (including the `S` security rules), ruff format, ty; the full `pytest` run with the coverage gate on Testcontainers (`HYPOTHESIS_PROFILE=ci`); `uv audit --frozen`; `CI passed` collects them for branch protection |
| `.github/workflows/weekly.yml` | Mondays 03:23 UTC, by hand | the full suite with `HYPOTHESIS_PROFILE=thorough`; mutmut with a report in the job summary |

Actions are pinned by commit SHA with the version as a comment; uv is pinned by version (`UV_VERSION`). Weekly rather than nightly because the repository is private and its Actions minutes are limited. A red `ci.yml` run is reproduced locally with the same command (`uv run pytest`); for a Hypothesis failure, set `HYPOTHESIS_PROFILE=ci` and add the printed `@reproduce_failure` decorator; for an order-dependent failure, pass the printed seed.
