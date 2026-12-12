# Audit trail

How security-relevant events are recorded so that a later change or deletion is detected. Form: explanation with reference tables. The decision is [ADR 0025](adr/0025-tamper-evident-audit-trail.md); the columns are in [database.md](database.md#schema-audit-trail-core).

## Where the parts live

| Part | Where | Why there |
|---|---|---|
| Tables, `record_audit`, sealer, verification, retention | core, `src/app/core/audit/` | every module writes events, `users` and `auth` included, which may not import a module to their right; the trail must work when the `audit` module is removed |
| SQL functions (`audit_seal`, `audit_verify`, ...) | migration `c3d81f0b6a27` | they run as the table owner, so the application role needs no write rights on the chain |
| Sealer loop | relay process, `python -m app.relay` | one process, one replica; see [The sealer](#the-sealer) |
| `python -m app.cli audit verify` | `src/app/cli/audit.py` | the operator's check |
| sqladmin views (events, subjects, client data) | module `audit`, `src/app/modules/audit/` | what people look at; roadmap M2.3 adds the search API and the chain status there |

## Writing an event

```python
from app.core import ActorType, record_audit

await record_audit(
    db,
    "notes.note_deleted",
    actor_type=ActorType.USER,
    actor_user_id=user.id,
    details={"note_id": str(note.id)},
    ip_address=request.client.host if request.client else None,
    user_agent=request.headers.get("user-agent"),
)
await db.commit()
```

- The event type is `<module>.<value>` of a `StrEnum` the module declares in `Module.audit_events` ([modules.md](modules.md#what-a-module-declares)). `record_audit` refuses a malformed type.
- Call it in the use case's transaction, before the commit. A rollback drops the event with the change, so an event exists exactly when its change does. A refusal that must stay recorded (a failed password) commits before it raises, like `auth` does.
- `details` is a flat mapping of strings, numbers, booleans and `None`: ids, counts, reasons. Never a name, an email address, an IP, free text or a secret. Everything in `details` is hashed and kept 365 days.
- Users are stored as pseudonyms: `actor_user_id` and `target_user_id` become a random UUID from `audit_subjects`, never the user id.
- The client IP and the user agent go into `audit_event_pii`, outside the hash, and are deleted after `AUDIT_PII_RETENTION_DAYS`.
- `request_id` comes from the request's log context; the database sets `occurred_at`.

A request only inserts. It takes no lock, so writers never wait for each other. The one exception is the first event of a user: two of them in parallel insert the same `audit_subjects` row, and the second waits for the first transaction.

### Actors

| `actor_type` | Meaning | Examples in `auth` |
|---|---|---|
| `user` | the request proved control of the account: a password, a session, a mailed token | login, logout, password change, email verified, reset completed |
| `anonymous` | the request proved nothing | a failed login, a login on a locked account, a reset request |
| `system` | the clock or a job | an expired lock lifted, a reused refresh family revoked, a lock notice sent |
| `admin` | the admin panel; until roadmap M2.6 one shared login, so no pseudonym and no name | lock, unlock, deactivate, force password change, revoke session |
| `api_key` | an API key (roadmap M1.3) | |

The `auth` helper `audit(db, event, user_id, request, details, actor=...)` sets the account as the target and, for `ActorType.USER`, also as the actor.

## Core events

The core writes some events itself. Their types are the `CoreAuditEvent` values, stored as `core.<value>`; a module cannot declare the prefix `core`.

| Event | Written by | Details |
|---|---|---|
| `core.flag_changed`, `core.flag_override_changed`, `core.setting_changed` | the runtime functions and the `flag` and `setting` commands ([runtime-config.md](runtime-config.md#changing-values)) | name, old and new value |
| `core.log_level_changed` | `set_log_level` ([logging.md](logging.md#runtime-log-levels)) | target, old and new level |
| `core.platform_role_granted` | `grant_platform_role` ([permissions.md](permissions.md#audit-events)) | `assignment_id`, `role`, `starts_at`, `ends_at` |
| `core.platform_role_revoked` | `revoke_platform_role` | `assignment_id`, `role` |

## The chain

The sealer chains the rows in batches. One chain is one UTC day of sealing (`chain`, a date); inside it `seq` counts from 1 without gaps.

```
row_hash = sha256( prev_hash ‖ "|v1|" ‖ chain ‖ "|" ‖ seq ‖ "|" ‖ canonical row )
```

- The canonical row is `jsonb_build_object(...)::text` of `id`, `occurred_at`, `actor_type`, `actor_pseudonym`, `org_id`, `event_type`, `target_type`, `target_ref`, `request_id` and `details`. `jsonb` orders keys and drops whitespace, so the text is stable.
- `occurred_at` enters as explicit UTC text (`YYYY-MM-DDTHH:MI:SS.USZ`), never through the session's `TimeZone`; the functions also pin `timezone = 'UTC'` and `search_path`.
- `v1` names the format. A future format gets a new tag, and the old chains still verify.
- The client data in `audit_event_pii` is not hashed: it must be deletable after 90 days. It can therefore be changed without detection.
- The first row of a day links to the head of the previous closed day (its checkpoint), so the days form one chain. The first row ever links to 64 zeros.
- A row committed late (a long transaction) is sealed in a later round, so `seq` follows the sealing order, not `occurred_at`.

### The sealer

The relay process runs `seal_pending` every `AUDIT_SEAL_SECONDS` (5 s):

1. `audit_seal(1000)` in its own transaction, repeated while a batch is full. It runs as the owner (`SECURITY DEFINER`) and takes `pg_try_advisory_xact_lock`, so a second sealer seals nothing.
2. First it closes every past day without a checkpoint, empty days included: it writes the day's last `seq` and head hash to `audit_checkpoints`. An empty day carries the previous head on.
3. Then it chains up to 1000 unsealed rows, oldest id first, into today's chain.
4. After a round that sealed rows it logs `audit.sealed` with `chain`, `last_seq` and `head_hash`. After closing a day it logs `audit.chain_closed` and verifies that day; every problem is logged as `audit.chain_broken` (ERROR) and counted.

`audit_seal_at(limit, day)` does the work for any day. Only the owner may call it; the tests use it to build past days.

### Checkpoints

A hash chain inside the database only proves that it is consistent with itself. Someone with owner rights can change rows and recompute every hash after them. Heads outside the database catch that:

- `audit.sealed` puts the head into the log stream every few seconds, and `audit.chain_closed` the head of every day. Compare a logged head with the database to find a rewrite. The window for an undetected change of the newest rows is one seal interval, not a day.
- The heads are as safe as the logs: Loki runs on the same server. A copy with object lock outside the server follows open decision D15; Garage cannot hold it (no Object Lock).
- `audit_checkpoints` keeps every head, also after its day was pruned, so the oldest remaining day still links.

### Verifying

```bash
uv run python -m app.cli audit verify                       # the last AUDIT_RETENTION_DAYS days
uv run python -m app.cli audit verify --from 2026-12-01 --to 2026-12-10
```

Exit code 0 prints `OK audit chains <from> to <to>`; 1 prints one `BROKEN chain=<day> seq=<n> problem=<kind>` line per problem.

| Problem | Meaning |
|---|---|
| `hash_mismatch` | a row changed after it was sealed |
| `prev_hash_mismatch` | the row before it was deleted or changed |
| `missing_rows` | a gap in `seq`: rows were deleted |
| `checkpoint_mismatch` | a closed day does not end where its checkpoint says: rows at its end, or the whole day, were deleted |
| `checkpoint_missing` | a closed day without a checkpoint, while later days have one |

Not detected: a change of the newest, not yet closed day that also recomputes the hashes, or the deletion of its last rows; only the logged heads show it. Deleting the newest checkpoint is repaired by the next seal round.

## Retention and erasure

| What | How long | How |
|---|---|---|
| Events | `AUDIT_RETENTION_DAYS`, default and minimum 365 | daily task `maintenance.audit_retention` (04:23 UTC) calls `audit_prune(days)`; it deletes closed days only, with their client data |
| Client IP and user agent | `AUDIT_PII_RETENTION_DAYS`, default 90 (owner decision 2026-12-10) | the same task calls `audit_purge_pii(days)` |
| Checkpoints | for good | one row per day |
| Pseudonym → user | until the account is deleted | `forget_audit_subject(db, user_id)` |

`audit_prune` refuses fewer than 365 days, so a compromised application cannot empty the trail; only a new revision of the function lowers the floor. The account deletion of roadmap M1.4 calls `forget_audit_subject` in its transaction: it deletes the pseudonym row and the client data of the events the user caused. The events stay, and every chain stays valid, because they hold only the pseudonym, which then names no one. Client data of events about the user that someone else caused (a stranger's failed login) is the stranger's and ages out after 90 days.

## Rights

| Role | `audit_events` | `audit_subjects`, `audit_event_pii` | `audit_checkpoints` | Functions |
|---|---|---|---|---|
| `app_rw` | `SELECT`; `INSERT` of the request columns only (not `occurred_at`, not the chain columns) | `SELECT`, `INSERT` | `SELECT` | `audit_seal`, `audit_prune`, `audit_purge_pii`, `audit_forget_subject`, `audit_verify`, `audit_row_hash` |
| `app_ro` | `SELECT` | `SELECT` | `SELECT` | `audit_verify`, `audit_row_hash` |
| `app_owner` | owns everything | | | also `audit_seal_at` |

`EXECUTE` on every function is revoked from `PUBLIC`. The definer functions set `search_path = pg_catalog, public`.

## Monitoring

The relay serves these on its metrics port ([monitoring.md](monitoring.md)):

| Metric | Alert when |
|---|---|
| `audit_unsealed_oldest_age_seconds` | above a minute: the sealer is down or failing |
| `audit_seal_errors_total` | rising |
| `audit_verify_failures_total` | above 0: a closed day does not verify |
| `audit_events_sealed_total` | |
