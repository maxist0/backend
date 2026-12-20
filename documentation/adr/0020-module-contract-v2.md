---
status: accepted (amended by ADR 0029 and ADR 0034)
date: 2026-12-10
decision-makers: project owner
---

# Module contract v2: a module declares everything the platform aggregates

Amends [ADR 0001](0001-core-and-module-contract.md) and [ADR 0006](0006-slim-admin-via-services.md).

## Context and Problem Statement

`Module` had five fields: `name`, `router`, `models`, `tasks`, `admin_views`. The default module set ([ADR 0019](0019-default-module-set-and-layers.md)) needs more from each module: the permissions it checks, its feature flags and runtime settings, the audit events it writes, the outbox topics it publishes and listens to, its notification types, its part of the data export and the account deletion, and its pages in the admin control plane. Without a place in the contract, each of these would be a list in the core or in the `admin` module that every new module edits, which ADR 0001 rules out.

How does a module declare all of this, and who checks the declarations?

## Decision Drivers

* Registering a module in `MODULES` stays the only step.
* A broken declaration fails at startup, not when an admin opens a page.
* The `admin` module holds only the integration; each module owns its admin pages.
* No collisions between modules, whatever their names.

## Considered Options

* One `Module` with typed declaration fields, checked by a registry at startup.
* Separate registration calls per concern (`register_permission(...)`, `register_flag(...)`) at import time.
* A central list per concern in the core or in `admin`.

## Decision Outcome

Chosen option: "one `Module` with typed declaration fields, checked by a registry at startup", because it keeps one registration point and turns every mistake into a startup error.

* `app.core.contract` defines `Module` with `name`, `router`, `models`, `tasks`, `can_disable`, `permissions`, `flags`, `runtime_settings`, `audit_events`, `topics`, `subscriptions`, `notifications`, `user_data` and `admin`, and the frozen types of the declarations: `Permission`, `Flag`, `RuntimeSetting`, `NotificationType`, `UserDataHooks`, `Subscription`, `AdminContribution`, `AdminNavItem`, `AdminJob`.
* `Module.admin_views` moves to `AdminContribution.views`.
* Every name carries its module's prefix: `<module>:` for permissions, `<module>.` for flags, settings, topics and notification types; audit event types are stored as `<module>.<value>`. `module.<name>.enabled` is reserved for the kill switch the registry adds to every module with `can_disable` (all but `users` and `auth`).
* `build_registry(MODULES)` runs in the API (`app.state.registry`) and in the worker. It refuses a duplicate name, a missing prefix, a subscription to an undeclared topic, an admin entry naming an undeclared permission and a task name defined twice, with `RegistryError`.
* A module's admin router is mounted under `<API_PREFIX>/admin/<module>`, outside the OpenAPI document, behind `admin_access`. Until the admin session exists (Roadmap M2.6) that dependency answers 404 to every request.
* The fields are declared now, before every consumer exists; each consumer (permissions M1.1, flags M0.6, outbox M0.3, audit M0.4, notifications M2.4, data export M1.4, admin M2.6) reads them from the registry. Owner decision of 2026-12-10: the full contract in M0, not field by field.
* ADR 0006 stands: admin actions call services. Only the place where a module registers its views changes.

### Consequences

* Good, because a new module with permissions, flags and admin pages changes only its own package, `MODULES` and the OpenAPI snapshot.
* Good, because the permission catalogue, the flag list and the other unions are complete by construction and checked once.
* Good, because prefixed names make collisions between modules impossible and show the owner of every name.
* Bad, because fields without a consumer exist until their milestone lands; a module that fills one early gets no effect from it yet.
* Bad, because the contract is wider: a change to a declaration type changes every module that uses it.

## Pros and Cons of the Options

### Registration calls at import time

* Good, because a module could register conditionally.
* Bad, because the result depends on import order and side effects, which ADR 0001 rejected for discovery; tests would have to reset global state.

### Central lists

* Good, because one file shows every permission.
* Bad, because every new module edits the core or `admin`, which is what ADR 0001 removed.

## More Information

Code: `src/app/core/contract/`, `src/app/core/registry.py`. Tests: `tests/unit/core/test_registry.py`. Module authors: [modules.md → What a module declares](../modules.md#what-a-module-declares). Plan: [Roadmap M0.1](../roadmap.md#m01-module-contract-v2-and-registry).
