---
status: accepted
date: 2026-12-12
decision-makers: project owner
---

# The code follows the URL split: `users` for `/users/me`, `auth` for `/auth`; router packages

Supersedes the part "URLs follow the resource, code follows the responsibility" of [ADR 0008](0008-module-layout-and-users-auth-split.md) and amends [ADR 0018](0018-service-and-crud-packages.md).

## Context and Problem Statement

The API is already split in two. Under `/users/me/...` the signed-in user manages their own account; under `/auth/...` are the sign-in flows. ADR 0008 kept the code apart from that split. `users` owned only the `User` entity and the profile. Everything that needed credentials lived in `auth`, which therefore served `PUT /users/me/password`, `PUT /users/me/email` and, with roadmap M1.0, the MFA management, under the OpenAPI tag `users`. ADR 0008 had considered putting that code in `users` and rejected it, because `users` would have had to import `auth`.

In practice a developer looked for `/users/me` routes in the wrong module. And every new account feature (MFA, later passkeys, API keys, sessions) would have grown `auth`. At the same time each module had one `router.py` that grew with every route.

Where does the code of a route live, how do the two modules depend on each other, and how is a module's router organised?

## Decision Drivers

* A developer finds a route's code from its URL alone.
* Imports stay one-way (`core ← users ← auth ← app modules`), with no cycle and no lazy imports between modules.
* Small files: one route or one flow per file.
* No new mechanism (hooks, registries) for something plain imports can do.

## Considered Options

* Keep ADR 0008: URLs by resource, code by responsibility.
* Code by URL, with `users` and `auth` importing each other (lazy imports inside functions).
* Code by URL, and the account's data and building blocks move to `users`, so `auth` keeps importing only `users`.
* A third module `mfa` after `auth`, with a hook in `auth` for the MFA login step.

## Decision Outcome

Chosen: **code by URL, with the account's data in `users`** (owner decision 2026-12-12).

* **`users`** owns everything under `/users/me` and the account's data and building blocks:
  * tables: `users`, `password_credentials`, `sessions`, `email_tokens`, `mfa_methods`, `mfa_recovery_codes`;
  * building blocks: the password check with the lockout, `confirm_password`, the MFA code check, the session revocation, the email tokens, the mail templates and their sending;
  * its own audit events (`users.*`), topics, mail tasks, cleanup and the admin views of users and sessions.
* **`auth`** owns everything under `/auth`: register, login with its MFA step, refresh, the logouts, the password reset and the email verification.
  * It keeps only the table `login_challenges`, its audit events (`auth.*`) and topics, and thin mail tasks that send through `users`.
* **One-way imports.** `auth` imports `users`, never the other way round. `tests/unit/core/test_import_direction.py` already enforces this through the order of `MODULES`.
* **Audit event types** carry the prefix of the module that writes them. The lockout therefore writes `users.login_failed`, `users.account_locked` and `users.account_unlocked`, also for a login; the detail `context` tells a login from a confirmation.
* **Router packages.**
  * `router` is always a package: `router/__init__.py` builds the module's `APIRouter` with its `prefix` and `tags` and only includes the sub-routers.
  * One file per route or group of steps of one route, named after the route: `users/router/me.py`, `password.py`, `email.py`, `mfa.py`; `auth/router/login.py`, `logout.py`, `refresh.py`, `register.py`, `password.py`, `email.py`.
  * A `_shared.py` may hold helpers used by several route files, as in a service package.
* **`schemas`** may become a package under the same rule as `service` and `crud` (ADR 0018): only past about 500 lines, flat, a file or a package but not both.

### Consequences

* Good, because the URL names the module: `/users/me/mfa/totp` is in `users/router/mfa.py`, `/auth/login/mfa` in `auth/router/login.py`.
* Good, because imports stay one-way, without lazy imports or hooks.
* Good, because route files stay small, and adding a route adds a file instead of growing a long one.
* Bad, because `users` is now the larger module. Its `service` and `crud` are packages of several files.
* Bad, because one logical event family has two prefixes: a login writes `auth.login_success` but `users.login_failed`. Searches by event type must name both modules.
* Bad, because a mail of an `auth` flow goes through an `auth` task that calls `users`, so the same mail kind has two task names (`auth.send_token_email`, `users.send_token_email`).
* Neutral, because the tables are unchanged: only the Python module that owns a table changed.
* Neutral, because the renamed topics, task names, rate-limit policies and audit event types need no migration only while no production system exists (roadmap section 4: every database is a development database). A system that is running would lose mails queued under the old names, start the renamed rate-limit counters from zero, and keep its older audit rows under `auth.*` (an email change request was `auth.email_verification_sent` with `{"purpose": "change_email"}`, now `users.email_change_requested`). Such a rename after the first release needs a data migration of the outbox rows or aliases for one release.

## Pros and Cons of the Options

### Keep ADR 0008

* Good, because nothing moves.
* Bad, because the URL does not tell where the code is, and `auth` grows with every account feature.

### Mutual imports between `users` and `auth`

* Good, because the tables stay where they are.
* Bad, because a module-level import in either direction breaks the start: importing `app.modules.auth.<x>` runs `auth/__init__.py`, which imports `users` while it is being imported. Every import would have to sit inside a function, and the import test would need an exception list.

### A separate `mfa` module

* Good, because it separates passkeys and TOTP cleanly from login.
* Bad, because `auth` cannot import a module listed after it, so the login's MFA step would need a hook mechanism. MFA still needs the password check and the sessions, which would stay in `auth`.

## More Information

* `tests/unit/core/test_module_layout.py` enforces `router` as a package and the splittable layers.
* `tests/unit/core/test_import_direction.py` enforces the import direction and the sibling rule inside layer packages.
* [authentication.md](../authentication.md) describes the flows and which module owns which step.
