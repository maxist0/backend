---
status: accepted
date: 2026-12-10
decision-makers: project owner
---

# A default module set in three layers

Amends [ADR 0001](0001-core-and-module-contract.md) and [ADR 0008](0008-module-layout-and-users-auth-split.md).

## Context and Problem Statement

ADR 0001 made the core stable and left everything else to the app: the repository shipped `users` and `auth`, and "no business features" kept out anything a company would need on day one. A company that starts from this repository still has to build organizations, roles, legal pages and consent, notifications, file storage, an audit trail and an admin before its first feature. Each of those touches security and personal data, and each is the same in every web product.

What does the repository ship, and how do the parts depend on each other?

## Decision Drivers

* A company configures and starts; it does not build the platform first.
* "No business features" keeps its meaning: nothing is specific to one customer or one domain.
* A company can drop what it does not need without editing the rest.
* Imports stay one-way and checkable, as in ADR 0008.

## Considered Options

* Status quo: `users` and `auth` only.
* A default module set in three layers: core, platform modules, feature modules.
* Everything platform-wide in the core.

## Decision Outcome

Chosen option: "a default module set in three layers", because it gives a company the platform and keeps every part removable except the ones all others need.

* **Core** (`app.core`): infrastructure and primitives every module uses, also the primitives behind the platform modules (module contract and registry, outbox, audit writer, runtime settings and flags). Not removable.
* **Platform modules**: `users`, `auth`, `permissions`, `organizations`, `notification`, `storage`, `legal`, `config`, `audit`, `jobs`, `admin`. `users` and `auth` are not removable; the others are, together with the modules that depend on them.
* **Feature modules**: `support`, `news`, `ai`. Removable.
* Imports point one way, in the order of [roadmap 1.2](../roadmap.md#12-layers-and-import-order). A reaction that would point the wrong way goes through the outbox, not an import. `admin` imports no module; it reads the registry ([ADR 0020](0020-module-contract-v2.md)).
* The core may still change while the repository is in development; ADR 0001's "the core never changes" holds for apps built on a release.
* The module set is built in the milestones of the [roadmap](../roadmap.md); a module exists in `MODULES` only once it is built.

### Consequences

* Good, because a company gets accounts, organizations, roles, consent, notifications, files and an admin without building them.
* Good, because removing a module is one line in `MODULES` plus its dependants.
* Bad, because the repository grows: more code to keep secure and current, and more tests.
* Bad, because the core grows by the primitives the platform modules share.

## Pros and Cons of the Options

### Status quo

* Good, because it is small.
* Bad, because every company builds the same platform again, and the security-relevant parts (roles, audit, consent) are where a first version goes wrong.

### Everything in the core

* Good, because nothing depends on module order.
* Bad, because nothing could be removed, and the core would hold UI-facing features it does not need for every app.

## More Information

Owner decision of 2026-12-10, recorded with the roadmap rewrite: [roadmap 1 and 2](../roadmap.md#1-target-picture).
