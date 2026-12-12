---
status: accepted (amended by ADR 0032)
date: 2026-12-09
decision-makers: project owner
---

# A module's service and crud may be packages

Amends [ADR 0008](0008-module-layout-and-users-auth-split.md). [ADR 0032](0032-code-follows-the-url-split.md) adds `schemas` to the splittable layers and makes `router` always a package.

## Context and Problem Statement

ADR 0008 fixed the file names of a module: one `service.py`, one `crud.py`. In `auth` they grew to about 2,080 lines (52 functions for eight flows: registration, login with lockout, sessions, password reset and change, email verification and change, the worker side of the mails, cleanup, admin actions) and about 900 lines over five tables. A reader who wants the refresh flow scrolls past the lockout and the admin actions; a reviewer cannot see which flow a change touches. `test_module_layout.py` forbade any split.

The flows are not independent. They share the tables, the lock order (`email_tokens` → `users` → `sessions` → `password_credentials`), the audit helper and the email-token helpers, and they call each other: the password and the email change both run the login's password confirmation with its lockout, and the refresh issues tokens through the same function as the login.

## Decision Drivers

* A reader finds a flow by file name, as ADR 0008 intends for modules.
* No new concept for module authors; small modules stay one file per layer.
* Callers (`router.py`, `admin.py`, `tasks.py`, other modules) do not change.
* No import cycles; the order between the files is visible and tested.
* The lock order and the transaction rules stay in one place per layer.

## Considered Options

* Status quo: one file per layer, whatever its size.
* Sub-modules: split `auth` into several modules (`sessions`, `passwords`, ...), each with its own router, service and crud.
* A `services/` folder with one file per flow, plus `service.py` as a facade.
* `service/` and `crud/` as packages whose `__init__.py` re-exports the public names.

## Decision Outcome

Chosen option: "`service/` and `crud/` as packages", because it splits the code along the flows and tables without changing a single caller or adding a name to the module vocabulary.

* `service` and `crud` may each be a file or a package, never both. A package has an `__init__.py` and only flat `.py` files.
* Rule of thumb: split from about 500 lines; the service by use case or flow, crud by table or topic.
* `__init__.py` only imports and re-exports the public names and lists them in `__all__`. It holds no logic.
* A file inside the package imports from its sibling files, never from its own package `__init__`. A `_shared.py` holds helpers used by several files and imports no sibling. Helpers used by several files lose their leading underscore (pyright strict reports private names used across modules); helpers used by one file keep it.
* Service files call crud through the package (`crud.x(...)`), so a crud function can be replaced in one place.
* In `auth` the order is `_shared ← login ← {password, email_address}` and `_shared ← {registration, sessions, mail, admin_actions}`; `cleanup` stands alone. `crud/sessions.py` imports `lock_user` from `crud/login_state.py`.
* `test_module_layout.py` checks the package shape; `test_import_direction.py` checks the import rules for every module.

### Consequences

* Good, because each flow of `auth` is a file of 70 to 440 lines, and the shared part is one file of under 200 lines.
* Good, because `service.<name>` and `crud.<name>` work as before for every caller, the OpenAPI document is unchanged, and so are event names, metrics, error codes and the schema.
* Good, because small modules are unaffected: they keep one file per layer.
* Bad, because a test that monkeypatches a name must patch the file that uses it (`app.modules.auth.service.login.verify_password`, `app.modules.auth.service.sessions.create_session_tokens`). Patching the package only rebinds the package attribute; the sibling files bound the name when they were imported. A wrong target stays silent, so each such test must fail when its patch has no effect.
* Bad, because the `logger` field of a log line now names the file (`app.modules.auth.service.login` instead of `app.modules.auth.service`). Dashboards and alerts filter on event names, which did not change.
* Neutral, because `tasks.py` still imports `service` lazily inside each task: `_shared.py` imports the tasks to enqueue them, as `service.py` did.

## Pros and Cons of the Options

### Status quo

* Good, because nothing changes.
* Bad, because a 2,000-line file hides which flow a change touches, and the file keeps growing with every auth feature.

### Sub-modules

* Good, because each part would have its own router, models and tests.
* Bad, because the flows share tables, the lock order and the audit helper and call each other; split into modules they would import each other's internals, which the one-way module order (ADR 0008) forbids, or the shared part would move into the core.
* Bad, because a module is a unit an app registers in `MODULES`; several half-modules make `auth` harder to understand, not easier.

### `services/` plus a `service.py` facade

* Good, because callers keep `service.<name>`.
* Bad, because it adds a name to the module vocabulary and puts two places for one layer side by side; the package `__init__.py` does the facade's job without either.

## More Information

Code: `src/app/modules/auth/service/`, `src/app/modules/auth/crud/`. Rules for module authors: [AGENTS.md → Module layout](../../AGENTS.md#module-layout). Tests: `tests/unit/core/test_module_layout.py`, `tests/unit/core/test_import_direction.py`. Where to patch an imported name: Python documentation, `unittest.mock`, "Where to patch" (<https://docs.python.org/3/library/unittest.mock.html#where-to-patch>). Checked on 2026-12-09 with pyright and mypy strict: neither reports the `_shared` module name or the re-exports.
