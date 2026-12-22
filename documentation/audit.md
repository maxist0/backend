# Audit trail

How security-relevant events are recorded so that a later change or deletion is detected. Form: explanation with reference tables. The decision is [ADR 0025](adr/0025-tamper-evident-audit-trail.md); the columns are in [database.md](database.md#schema-audit-trail-core).

## Where the parts live

| Part | Where | Why there |
|---|---|---|
| Tables, `record_audit`, sealer, verification, retention | core, `src/app/core/audit/` | every module writes events, `users` and `auth` included, which may not import a module to their right; the trail must work when the `audit` module is removed |
| SQL functions (`audit_seal`, `audit_verify`, ...) | migration `c3d81f0b6a27` | they run as the table owner, so the application role needs no write rights on the chain |
| Sealer loop | relay process, `python -m app.relay` | one process, one replica; see [The sealer](#the-sealer) |
| `python -m app.cli audit verify` | `src/app/cli/audit.py` | the operator's check |
| Search API, chain status, verification on demand; sqladmin views | module `audit`, `src/app/modules/audit/` | what people look at; see [The admin API](#the-admin-api) |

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
- A change a person makes on purpose can carry a `reason=AuditReason(category, text)`: see [Reasons](#reasons).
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

### Reasons

An admin change of a log level, a kill switch, a flag or a setting carries a reason (owner decision of 2026-12-21; impersonation in roadmap M2.6 will reuse it). `AuditReason` (from `app.core`) has two parts, stored in two places:

| Part | Values | Stored in | Kept |
|---|---|---|---|
| `category` | `ReasonCategory`: `incident`, `incident_resolved` (the incident is over, a temporary change is taken back), `debugging`, `maintenance`, `rollout`, `support` (a ticket or a customer's request), `other` | `details["reason_category"]`, inside the hash | as long as the event |
| `text` | free text, trimmed, cut to 500 characters (`AUDIT_REASON_MAX_LENGTH`); the admin API requires 3 to 500 | `audit_event_pii.reason`, outside the hash | like the client data: `AUDIT_PII_RETENTION_DAYS`, and deleted with the account of the admin who wrote it |

The text may name people ("reported by Carla Nordmann"), so it never goes into `details`. `record_audit(..., reason=...)` writes the `audit_event_pii` row when there is an address, a user agent or a text; a category without a text writes none. It refuses `details` that already hold `reason_category`. The key `reason` in `details` is something else: the `users` admin actions record `"reason": "admin"` as the cause of a session revocation. The admin reads the text with the client data (`GET /admin/audit/events/{event_id}/client-data`, [Reading client data](#reading-client-data)). The core functions of the runtime log levels, flags and settings take `reason` and `ip_address` and pass them on; the CLI has `--reason-category` and `--reason` ([runtime-config.md → The CLI](runtime-config.md#the-cli)).

## Core events

The core writes some events itself. Their types are the `CoreAuditEvent` values, stored as `core.<value>`; a module cannot declare the prefix `core`.

| Event | Written by | Details |
|---|---|---|
| `core.flag_changed`, `core.flag_override_changed`, `core.setting_changed` | the runtime functions: the `flag` and `setting` commands and the admin API of `config` ([runtime-config.md](runtime-config.md#changing-values)) | name, old and new value; `reason_category` when a reason was given |
| `core.log_level_changed` | `set_log_level`, `clear_log_level` ([logging.md](logging.md#runtime-log-levels)) | target, old and new level, TTL; `reason_category` when a reason was given |
| `core.platform_role_granted` | `grant_platform_role` ([permissions.md](permissions.md#audit-events)) | `assignment_id`, `role`, `starts_at`, `ends_at` |
| `core.platform_role_revoked` | `revoke_platform_role` | `assignment_id`, `role` |
| `core.chain_sealed` | the sealer for each day it closes (actor `system`) | `chain`, `last_seq`, `head_hash`, `events`; see [Seal events](#seal-events) |
| `core.chain_verified` | the sealer for each day it closes (actor `system`), `POST /admin/audit/verifications` (actor `admin`) | `first`, `last`, `problems`, `first_problem`, `problem_days`; see [Verification events](#verification-events) |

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
4. After a round that sealed rows it logs `audit.sealed` with `chain`, `last_seq` and `head_hash`. After closing a day it records the closing as a `core.chain_sealed` event, verifies that day and records the result as a `core.chain_verified` event, both in one transaction and in this order; then it logs `audit.chain_closed`. Every problem is logged as `audit.chain_broken` (ERROR) and counted. The next round seals both events into the open chain.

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

The admin API runs the same check on demand (`POST /admin/audit/verifications`, [The admin API](#the-admin-api)).

### Verification events

Every verification is itself an audit event, `core.chain_verified`, inside the chain. There is no table of results: one in the same database would prove nothing against someone who can rewrite the audit tables, and the event shares the trail's rights, retention and tamper evidence. The trust anchor stays the copy of the heads outside the server (open decision D15, [Checkpoints](#checkpoints)).

| `details` key | Value |
|---|---|
| `first`, `last` | the days verified, `YYYY-MM-DD`, both inclusive |
| `problems` | the number of problems found |
| `first_problem` | the first one as `<day>#<seq> <problem>` (`<day> <problem>` without a `seq`), or `null` |
| `problem_days` | `<day>:<count>` per day with problems, comma-separated; empty when all verify |

An event with `problems` other than 0 counts as a failure in the search. The chain page reads the newest event; each day's status is what the newest event covering that day found.

Not detected: a change of the newest, not yet closed day that also recomputes the hashes, or the deletion of its last rows; only the logged heads show it. Deleting the newest checkpoint is repaired by the next seal round.

### Seal events

When the sealer closes a day with a checkpoint, it records `core.chain_sealed` (actor `system`), before that day's `core.chain_verified`. There is one per closed day, an empty day included, and none per seal round: a round runs every 5 seconds, and an event per round would flood the trail and give the sealer a new row to seal every time.

| `details` key | Value |
|---|---|
| `chain` | the closed day, `YYYY-MM-DD` |
| `last_seq` | the day's last `seq`, as in its checkpoint (0 for an empty day) |
| `head_hash` | the day's head, as in its checkpoint |
| `events` | the rows of the day's chain, counted when it closes |

The event lands in the next open chain, so a closed day's head becomes part of the following day's sealed chain: rewriting a closed day and its checkpoint later also breaks the hash of this event in the next day. The trail thereby holds every day's head once more, next to `audit_checkpoints` and the log line `audit.chain_closed`; it is not a copy outside the server (D15). If the closing step runs again for a day (its checkpoint was deleted and written anew), the sealer finds the day's `core.chain_sealed` and writes no second one; the verification is recorded again, because it is a new check.

## Retention and erasure

| What | How long | How |
|---|---|---|
| Events | `AUDIT_RETENTION_DAYS`, default and minimum 365 | daily task `maintenance.audit_retention` (04:23 UTC) calls `audit_prune(days)`; it deletes closed days only, with their client data |
| Client IP, user agent and reason text | `AUDIT_PII_RETENTION_DAYS`, default 90 (owner decision 2026-12-10) | the same task calls `audit_purge_pii(days)`; it deletes whole `audit_event_pii` rows |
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

## The admin API

The module `audit` serves the search and the chain status under `/api/v1/admin/audit`, behind the admin access token ([ADR 0021](adr/0021-admin-session-audience-and-step-up.md)); the routes are not in the OpenAPI document. Design: [ADR 0034](adr/0034-entity-references-and-audit-search.md).

| Method | Path | Permission | Answer |
|---|---|---|---|
| GET | `/events` | `audit:event.read` | `{items, next_cursor, total, total_capped}`; filters below; `limit` 1 to 200 (default 50), `sort` `occurred_at:desc` (default) or `occurred_at:asc`, `cursor` |
| GET | `/events/histogram` | `audit:event.read` | `{bucket, buckets: [{start, count, failures, by_module}]}` for the same filters; `occurred_from`, `occurred_to` required; `bucket` `1m`, `5m`, `15m`, `1h`, `6h`, `1d`, at most 500 buckets (422 at `bucket`); empty buckets are left out |
| GET | `/events/{event_id}` | `audit:event.read` | the item plus `chain`, `seq`, `prev_hash`, `row_hash`, `sealed_at`, `integrity` (`unsealed`, `ok`, `mismatch`: `audit_row_hash` computed again) and `has_client_data`; 404 `audit_event_not_found` |
| GET | `/events/{event_id}/client-data` | `audit:event.read` and `audit:pii.read` (sensitive: step-up) | `{ip_address, user_agent, reason}` (`reason`: the text of an [`AuditReason`](#reasons)); 404 `audit_client_data_not_found` when none is stored or it aged out; each answer is recorded as `audit.client_data_read` ([Reading client data](#reading-client-data)) |
| GET | `/event-types` | `audit:event.read` | every registered type by module, the core first, each with `failure` |
| GET | `/chain` | `audit:event.read` | `open` (the newest chain without a checkpoint, its `last_seq`, the unsealed count and the age of the oldest), `last_verification` (the newest `core.chain_verified`), `retention_days` |
| GET | `/chain/days` | `audit:event.read` | `from`, `to` (default the last 365 days, at most 366): each day oldest first with `last_seq` and `closed_at` of its checkpoint and `status` `open` (today), `ok`, `broken` (with `problems`) or `unchecked` |
| POST | `/verifications` | `audit:chain.verify` | body `{from, to}` (at most 366 days, none in the future); 201 `{event_id, first, last, ok, problems}` with the first 1,000 problems; writes `core.chain_verified` in the same transaction; `Idempotency-Key` |

**Filters of `/events` and the histogram.** `event_type`, `module`, `actor_type` and `outcome` (`success`, `failure`) are repeatable and widen among themselves; every filter narrows the result. `outcome=failure` means the types the modules declare in `Module.audit_failures` (today `users.login_failed`, `auth.admin_login_failed`) and the `core.chain_verified` events that found problems. `actor` and `target` take a user id, which the service turns into the pseudonym without creating one; they need `audit:subject.read` (403 `permission_denied`). `org_id` and `request_id` use the partial indexes of revision `94a038d4720e`. `sealed=true` selects the events the sealer has chained, `sealed=false` those it has not yet (`seq IS NULL`, the predicate of the partial index `ix_audit_events_unsealed`); a CHECK keeps the chain columns null together, so this is the same as `row_hash IS NULL`. `occurred_from` is inclusive, `occurred_to` exclusive (RFC 3339 with an offset); `from >= to` is a 422 at `query.occurred_to`. A cursor works only with the `sort` it came with. `total` counts up to 10,000 (`LIMIT 10001` in a subquery); `total_capped` is true beyond.

**References.** Each item lists `refs`: the actor and the target (users, as pseudonyms), the organization, and every `details` key a module declares as an `AuditRef`. Each has `role` (`actor`, `target`, `org`, `detail`), `key` (the `details` key), `kind` (the entity kind, for example `users.user`), `id`, `pseudonym` and `label`.

| What the admin holds | Actor, target | Other references |
|---|---|---|
| `audit:event.read` | pseudonym, `kind`; no `id`, no `label` | `id`, `kind`; `label` when the admin holds the kind's read permission |
| plus `audit:subject.read` | also `id` (the user id, `null` once forgotten); `label` with `users:user.read` | the same |

A user's label needs the id first, because a name reveals the person behind the pseudonym. Labels are resolved per page, one query per kind, through the kinds' resolvers ([modules.md](modules.md#entities-and-audit-references)).

**Rights matrix.**

| Permission | Default roles | Sensitive | Gives |
|---|---|---|---|
| `audit:event.read` | `admin`, `support` | no | the search, the histogram, one event, the event types, the chain status and days |
| `audit:subject.read` | `admin` | no | user ids and names of actors and targets; the `actor` and `target` filters |
| `audit:pii.read` | `admin` | yes (step-up) | the client IP, user agent and reason text of an event; every read is recorded as `audit.client_data_read` |
| `audit:chain.verify` | `admin` | no | `POST /verifications`; implies `audit:event.read` |

**Limits.** Reads: 600 a minute per admin (`audit.read.user`); verifications: 6 a minute per admin (`audit.verify.user`). An admin's verification is logged as `audit.chain_verified`.

### Reading client data

The client IP, the user agent and the reason text are personal data, so reading them is itself audited. Every answer of `GET /events/{event_id}/client-data` with data records the event `audit.client_data_read` of the module `audit`, in the request's transaction, and commits before it answers: the data leaves only with its record.

| Column | Value |
|---|---|
| actor | the admin (actor type `admin`), with the admin's client address |
| target | the user the read event is about, when it names one who is not forgotten; none otherwise |
| `details` | `{"event_id": "<uuid>"}`, declared as an `AuditRef` to the kind `audit.event`, so the search links it to the event that was read |

A 404 and a refused step-up record nothing. The structlog line `audit.client_data_read` with the admin's `user_id` and the event id stays for the log stream.

## Monitoring

The relay serves these on its metrics port ([monitoring.md](monitoring.md)):

| Metric | Alert when |
|---|---|
| `audit_unsealed_oldest_age_seconds` | above a minute: the sealer is down or failing |
| `audit_seal_errors_total` | rising |
| `audit_verify_failures_total` | above 0: a closed day does not verify |
| `audit_events_sealed_total` | |
