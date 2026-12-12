---
status: accepted
date: 2026-12-12
decision-makers: project owner
---

# CI on GitHub Actions, with generated and mutation tests

Decides open decision D5.

## Context and Problem Statement

The repository had no pipeline: the gates in AGENTS.md (lock check, ruff, ty, the full test suite with its coverage threshold, `uv audit`) ran only on a developer's machine. The backend and the frontend are separate private GitHub repositories; the frontend already runs GitHub Actions. Private repositories get a monthly budget of Actions minutes.

The suite tests the examples someone thought of: 1128 tests, branch coverage above 85 %. It does not generate input, it does not check that every answer matches the published contract, the migrations are tested as a whole run rather than revision by revision, the order of the tests is always the same, and nothing tells whether a test would notice a changed line.

Which platform runs the gates, and which test tools close those gaps?

## Decision Drivers

* The gates of the definition of done run on every change, without a developer's machine.
* The minutes budget of a private repository.
* A tool must find a class of defect the suite cannot find today, and run on Python 3.14.
* Every tool works on Windows too, or runs only in CI.

## Considered Options

* GitHub Actions, with the tools below.
* GitLab CI (the repository would have to move or be mirrored).

## Decision Outcome

Chosen option: "GitHub Actions", because the code is on GitHub and the frontend already uses it.

Two workflows in `.github/workflows/`:

* `ci.yml` on every pull request and every push to `master`: `uv lock --check`, ruff (its rule set includes `S`, the flake8-bandit port), ruff format, ty, the full `pytest` run with the coverage gate (Testcontainers on the runner's Docker), and `uv audit`. One job `CI passed` collects the result for branch protection. No image build for now.
* `weekly.yml` on Mondays and by hand: the full suite with ten times the Hypothesis examples, and mutation testing with mutmut (a report, not a gate).

Actions are pinned by commit SHA with the version in a comment, and uv by version. Jobs read the repository only.

New test tools (versions verified on 2026-12-12; all list Python 3.14 except pytest-timeout, which is pure Python and runs on it):

| Tool | Gap it closes | Where |
|---|---|---|
| Schemathesis 4.35 | answers that break the contract: 5xx, undocumented status codes, content types or headers, bodies outside their schema, invalid input accepted | `tests/integration/contract/test_openapi_fuzz.py`; requests from the committed OpenAPI snapshot, sent through the suite's own `TestClient` |
| Hypothesis 6.173 | input nobody wrote down, for the pure security helpers (cursors, access tokens, idempotency keys and fingerprints, TOTP, secret encryption, recovery codes) | property tests next to the example tests; profiles `dev`, `ci`, `thorough`, `mutation` in `tests/conftest.py` |
| pytest-alembic 0.13 | a revision that only works together with others, a second head, a downgrade that fails half-way | four built-in checks in `tests/integration/core/test_migrations.py`; a catalog comparison of our own per revision for a downgrade that leaves something behind (the plugin's experimental check holds one transaction around all revisions, which an `autocommit_block()` revision cannot run in) |
| pytest-randomly 5.1 | tests that pass only in their usual order | on for every run |
| pytest-timeout 2.4 | a hanging test that blocks the run until the job timeout | `timeout` in `[tool.pytest.ini_options]` |
| mutmut 3.10 | tests that run a line but would not notice it changed | `[tool.mutmut]`; weekly; group `mutation` |

Not adopted:

* **pip-audit:** `uv audit` checks the same lock file against the same advisory data.
* **bandit:** ruff's `S` rules are its port and already run.
* **An async HTTP client in the tests:** the sync `TestClient` is deliberate ([ADR 0007](0007-test-split-unit-integration.md), the Windows event loop); a switch would touch every integration test without finding anything new.
* **polyfactory:** the tests build their data through the API helpers, the way a client does.
* **Later, when there is a use:** respx when a module calls an HTTP API; BOLA tests (Schemathesis' `object_level_authorization`, two users and a foreign id) when the first route takes an object id ([Roadmap M1.1](../roadmap.md#m11-permissions)); load tests against a staging environment ([Roadmap Q4](../roadmap.md#q4-tests-and-performance)).

### Consequences

* Good, because every change runs the definition of done's gates.
* Good, because the contract is now checked against the running app, not only against the snapshot.
* Good, because a property test that fails prints the example that reproduces it.
* Bad, because a run takes longer: the contract fuzzing adds about 75 s and the migration checks about 10 s to the integration suite (measured locally on 2026-12-12; the full run took about 10 minutes before).
* Bad, because mutmut runs each mutant in a process of its own, so it can only use unit tests: integration tests would start containers per mutant. The auth and account flows, tested on containers, are mutated only where unit tests reach them. Mutating them needs a shared test database and serial runs: a later change if the weekly report proves useful.
* Neutral, because the weekly schedule trades findings for minutes; it can become nightly when the budget allows.
* Neutral, because the first findings are known: the contract fuzzing found one undocumented status code (`POST /auth/login/mfa` answered 400 to a body that is not JSON; now documented), and the first mutmut run (2026-12-12, 648 mutants, 16 minutes on Windows) killed 536; most of the 104 survivors change log text, the rest are checks only the integration tests cover (the token issuer, the `Origin` header).

## Pros and Cons of the Options

### GitLab CI

* Good, because its free tier includes more compute minutes for private projects.
* Bad, because the code and the frontend's pipeline are on GitHub.

## More Information

* Schemathesis, Python API: <https://schemathesis.readthedocs.io/>
* Hypothesis settings profiles: <https://hypothesis.readthedocs.io/en/latest/reference/api.html#settings>
* pytest-alembic built-in tests: <https://pytest-alembic.readthedocs.io/en/latest/tests.html>
* mutmut configuration: <https://mutmut.readthedocs.io/>
* GitHub Actions security hardening (pinning by SHA): <https://docs.github.com/en/actions/security-for-github-actions/security-guides/security-hardening-for-github-actions>
