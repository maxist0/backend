---
status: accepted
date: 2026-12-20
decision-makers: project owner
---

# Entity references in the module contract, and the audit search with verification events

Extends the module contract of [ADR 0020](0020-module-contract-v2.md) and the audit trail of [ADR 0025](0025-tamper-evident-audit-trail.md). Roadmap M2.3.

## Context and Problem Statement

The audit trail is core, and every module writes to it. An admin who searches it sees event types, pseudonyms and ids in `details` (`session_id`, `role_id`, `assignment_id`). To make the search useful the admin needs to know what each id names, see a readable name where they may, and (in the admin frontend) open the object. The `audit` module sits at the end of the import chain: it must not import `users`, `organizations` or `permissions`, and a module added later must plug in without a change to `audit` or the core.

The same key also means different things in different modules: `assignment_id` is a platform role assignment in the core's `core.platform_role_granted` events and an organization role assignment in `organizations.role_assigned`.

The owner also asked for an on-demand verification of the hash chain and a status page. Where does the result of a verification live?

## Decision Drivers

* `audit` imports only `app.core`; a new module adds its references by declaration.
* No personal data without the matching permission: user ids need `audit:subject.read`, labels need the permission of the object's kind.
* One meaning per key and event module, checked at startup.
* A stored verification result must not suggest more trust than it gives.
* Simplicity: no new table, no new process.

## Considered Options

For the references:

* Declarations in the module contract: entity kinds with a batched label resolver, and audit references from `details` keys to kinds.
* `audit` imports the modules and queries their tables.
* No references: the search shows raw ids only.

For the verification result:

* A table `audit_verifications`.
* An audit event `core.chain_verified` in the chain itself.
* Logs only.

## Decision Outcome

Chosen options: "declarations in the module contract" and "an audit event `core.chain_verified`". Owner decisions of 2026-12-20.

* `Module` gets three fields:
  * `entities: tuple[EntityKind, ...]`: `EntityKind(name, read_permission, resolve=None, audit_columns=())`. `name` is `<module>.<kind>` (`users.user`). `resolve(db, ids) -> Mapping[str, EntityLabel]` returns labels for a batch of ids in one query; a kind without it shows only ids (organization roles and groups sit behind row-level security per organization, so a batch across organizations cannot read their names). `read_permission` is a declared platform permission: a label is resolved only for an admin who holds it. `audit_columns` names the `audit_events` columns (`actor`, `target`, `org`) that point at the kind; each column belongs to one kind.
  * `audit_refs: tuple[AuditRef, ...]`: `AuditRef(key, kind, event_module=None)` says that `details[key]` of the declaring module's events (or of `event_module`'s, `core` for the core's own) holds the id of an entity of `kind`. A module may name a kind of a module it depends on (`auth` declares `session_id` as `users.session`).
  * `audit_failures: tuple[StrEnum, ...]`: the members of `audit_events` that record a failure (`users.login_failed`, `auth.admin_login_failed`). The search's `outcome` filter uses them.
* `build_registry` checks the kind prefixes, the read permissions (declared, platform scope), the columns (known, once), the references (known kind, known event module, one meaning per `(event module, key)`) and that each failure is a member of the module's own enum. The registry holds `entities`, `audit_columns`, `audit_refs` and `audit_failure_types`.
* The audit service collects the references of one page, resolves user pseudonyms with one query when the admin holds `audit:subject.read`, and calls each kind's resolver once per page with the ids whose kind the admin may read. A user's label also needs its id, so it needs `audit:subject.read` too: a name would reveal the person behind the pseudonym.
* Every verification is an audit event `core.chain_verified` (`details`: `first`, `last`, `problems`, `first_problem`, `problem_days`). The sealer writes one per day it closes (actor `system`); `POST /admin/audit/verifications` writes one with the admin as actor, in the transaction of the answer. The status page reads the newest from the trail; the day strip takes, for each day, the newest verification that covers it. An event with `problems > 0` counts as a failure.
* Permissions of the module `audit`: `audit:event.read` (admin, support), `audit:subject.read` (admin), `audit:pii.read` (admin, sensitive: step-up), `audit:chain.verify` (admin, implies `audit:event.read`). The module `organizations` adds `organizations:organization.read` (platform scope; admin, support) as the read permission of its kinds.
* Partial indexes on `audit_events (org_id, occurred_at)` and `(request_id)`, built concurrently (revision `94a038d4720e`).

### Consequences

* Good, because a new module labels its objects in the search by declaring a kind and its keys; neither `audit` nor the core changes.
* Good, because a broken declaration (a key with two meanings, a kind without a permission) stops the startup.
* Good, because the verifications are inside the chain: deleting or changing one breaks the chain like any other event.
* Bad, because the resolvers run once per page and kind; a module's resolver must stay one indexed query.
* Bad, because roles and groups of organizations have no label until a cross-organization read exists for them.
* Neutral, because a verification in the database proves only that the chains are consistent with themselves. Someone with owner rights can rewrite the trail and its verification events alike; the trust anchor is the copy of the heads outside the server, open decision D15.

## Pros and Cons of the Options

### Declarations in the module contract

* Good, because the import direction stays `core ← users ← ... ← audit` and modules added later are covered.
* Bad, because the contract grows by three fields.

### `audit` imports the modules

* Good, because there is no new declaration.
* Bad, because `audit` would depend on every module, and every new module would need a change to `audit`.

### Raw ids only

* Good, because nothing is built.
* Bad, because an admin cannot tell what an id names, which is the point of the search.

### A table `audit_verifications`

* Good, because the results are easy to query.
* Bad, because it lives in the same database as the trail: whoever can rewrite the trail can rewrite the table, so it adds no trust and needs its own rights, retention and tests.

### An audit event `core.chain_verified`

* Good, because no new table; the results share the trail's rights, retention and tamper evidence.
* Bad, because reading the day strip scans the verification events of the range (bounded: one a day from the sealer plus the admins' checks).

### Logs only

* Good, because the sealer already logs every problem.
* Bad, because the admin frontend cannot read the logs.

## Amendment 2026-12-20: seal events, audited client-data reads, the sealed filter

Owner decision of 2026-12-20, after the first review of the admin pages.

* **`core.chain_sealed`.** When the sealer closes a day with a checkpoint, it records `core.chain_sealed` (actor `system`, details `chain`, `last_seq`, `head_hash`, `events`), in the same transaction as the day's verification and before its `core.chain_verified`. One event per closed day, not per seal round: a round runs every 5 seconds, so an event per round would flood the trail, and each event would itself need sealing in the next round, so the sealer would never be idle. The event lands in the next open chain, so a closed day's head becomes part of the following day's sealed chain. A closing step that runs again for the same day writes no second event; the sealer looks for the day's event first.
* **`audit.client_data_read`.** Reading the client data of an event is personal data access, so it is recorded as an event of the module `audit` (actor the admin, target the read event's user, `details.event_id` declared as an `AuditRef` to `audit.event`) in the request's transaction. Only an answer with data records it; a 404 or a refused step-up records nothing. The module thereby declares `audit_events` and `audit_refs`, which this ADR left empty.
* **`sealed` filter.** The search and the histogram take `sealed=true|false`, on `seq IS NULL`, the predicate of the partial index the sealer scans.

Design: [audit.md → Seal events](../audit.md#seal-events), [Reading client data](../audit.md#reading-client-data).

## More Information

Design and the API: [audit.md](../audit.md#the-admin-api). Declaring kinds and references: [modules.md](../modules.md#entities-and-audit-references).
