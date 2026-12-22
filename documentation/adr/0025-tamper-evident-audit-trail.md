---
status: accepted (amended by ADR 0034; note 2026-12-21)
date: 2026-12-10
decision-makers: project owner
---

# Tamper-evident audit trail: pseudonymised hash chain, sealer, checkpoints, 365-day retention

Supersedes the audit table `auth_audit_log` of [ADR 0008](0008-module-layout-and-users-auth-split.md). Settles the README Phase 7 item on audit retention.

## Context and Problem Statement

`auth` wrote its audit rows to `auth_audit_log`: kept without end, with the client IP, the user agent and free text (including the admin's user name) in plain text. Anyone with database access could change or delete a row unnoticed. The default module set ([ADR 0019](0019-default-module-set-and-layers.md)) needs one audit trail that every module writes to, that keeps personal data only as long as needed, and that survives an account deletion.

How is an audit event recorded so that a later change or deletion is detected, without slowing the requests that write it and without keeping personal data longer than needed?

## Decision Drivers

* Tamper evidence: a changed or deleted row is found and named.
* No waiting: a request that writes an event never waits for another one.
* GDPR: personal data is pseudonymised or deleted after a short time; an account deletion leaves no link to the person, and the trail still verifies.
* The application role cannot change history.
* Little machinery: PostgreSQL and the existing relay process.

## Considered Options

* Keep `auth_audit_log` (status quo).
* A hash chain formed in the request, under an advisory lock per chain.
* A hash chain formed by a sealer after the commit, one chain per UTC day.
* An external append-only store (a log service or WORM storage) only.

## Decision Outcome

Chosen option: "a hash chain formed by a sealer", because it gives tamper evidence without serialising the writers. Owner decisions of 2026-12-10: the sealer instead of a lock in the request, client IPs kept in full for 90 days, events 365 days.

* Core tables `audit_events`, `audit_subjects` (pseudonym → user id), `audit_event_pii` (IP and user agent) and `audit_checkpoints`; the writer `record_audit` is core, because every module writes and `users`/`auth` cannot import a module to their right. The module `audit` holds the sqladmin views now and the search API later (roadmap M2.3).
* A request only inserts. The sealer in the relay process calls `audit_seal()` every 5 s: it closes past days with a checkpoint and chains new rows with `SHA-256(prev_hash ‖ v1 ‖ chain ‖ seq ‖ canonical jsonb row)`. Days link through their checkpoints.
* The sealer logs the head after every round and every closed day, so the heads exist outside the database; it verifies each day it closes. An offsite copy with object lock follows D15.
* `app_rw` may insert only the request columns of `audit_events` and cannot update or delete any audit row. The SQL functions run as the owner, with `EXECUTE` revoked from `PUBLIC`. `audit_prune` refuses fewer than 365 days.
* Users appear only as random pseudonyms; `forget_audit_subject` deletes the pseudonym row and the user's client data, and the chains stay valid.
* `details` is structured and free of personal data. The admin actions record the actor type `admin` without a name until the admin session of roadmap M2.6.
* `auth_audit_log` is dropped without migrating its rows (development data only); the throttle of the account-locked mail moves to `users.lock_notice_sent_at`.

### Consequences

* Good, because a change or deletion of a sealed row is found by `python -m app.cli audit verify` and named by day and place.
* Good, because writers take no lock; the sealer runs beside them.
* Good, because the trail holds no plain personal data after 90 days and none linkable after an account deletion.
* Bad, because a row is unchained for up to a few seconds, and a change of the newest rows that also recomputes the hashes is found only against the logged heads.
* Bad, because the client data is outside the hash and can be changed undetected; it has to be deletable.
* Bad, because the sealer is one more job of the relay process to monitor (`audit_unsealed_oldest_age_seconds`, `audit_verify_failures_total`).
* Neutral, because the logged heads are only as safe as the log store until D15 provides an offsite copy.

## Pros and Cons of the Options

### Keep `auth_audit_log`

* Good, because nothing changes.
* Bad, because changes are undetectable, personal data stays for good, and other modules have nowhere to write.

### Hash chain in the request under an advisory lock

* Good, because a row is chained the moment it commits.
* Bad, because every transaction that writes an event waits for the previous one on the same chain, including the long ones (Argon2 runs outside, but the commit order still serialises).

### Hash chain by a sealer

* Good, because writers stay independent and the chain is still complete within seconds.
* Bad, because of the short unchained window and one more background job.

### External append-only store only

* Good, because the store itself prevents changes.
* Bad, because it needs a service the single-server setup does not have yet (D15), and queries for the admin and the account deletion would go to two places.

## More Information

Design and operation: [audit.md](../audit.md). Schema: [database.md](../database.md#schema-audit-trail-core). Roadmap item M0.4.

## Note 2026-12-21: reason text in `audit_event_pii`

`audit_event_pii` gains the nullable column `reason` (revision `993d23dba3cf`): the free text of an `AuditReason` an admin gives for a change ([ADR 0029 → Amendment 2026-12-21](0029-runtime-flags-settings-and-kill-switches.md#amendment-2026-12-21-the-admin-api-in-module-config-reasons), [audit.md → Reasons](../audit.md#reasons)). It is outside the hash like the address and the user agent, and `audit_purge_pii` and `audit_forget_subject` delete it with them, because both delete whole rows. The reason's category goes into the hashed `details` as `reason_category`. The rights are unchanged: `app_rw` inserts and selects, and cannot update or delete a row.
