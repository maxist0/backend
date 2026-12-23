# Authentication

How users prove their identity: registration, login, sessions, tokens, locks, emails and the admin actions. Form: explanation with reference tables. The routes are listed in [api.md](api.md#module-routes); the table definitions are in [database.md](database.md#schema-users-and-auth).

The code is in two built-in modules, split by URL ([ADR 0032](adr/0032-code-follows-the-url-split.md)):

| Module | Owns |
|---|---|
| `src/app/modules/users/` | everything under `/users/me` (profile, password change, email change, MFA setup and recovery codes); the account's data (`users`, `password_credentials`, `sessions`, `email_tokens`, `mfa_methods`, `mfa_recovery_codes`) and its building blocks: the password check with the lockout (`service/credentials.py`), the session revocation, the email tokens, the MFA code check, the mails and their templates; `CurrentUser` and `OptionalUser`; the admin views of users and sessions; its audit events `users.*` |
| `src/app/modules/auth/` | the sign-in flows under `/auth` (register, login with its MFA step, refresh, logouts, password reset, email verification); the table `login_challenges`; its audit events `auth.*`; thin mail tasks that send through `users` |

`auth` imports `users`, never the other way round. Audit event types carry the prefix of the module that writes them ([audit.md](audit.md)): the lockout is in `users`, so a failed login writes `users.login_failed`, while a successful one writes `auth.login_success`.

Token encoding, Argon2 hashing and token hashing are core infrastructure in `src/app/core/security.py`, so `users` can resolve the current user without importing `auth`.

## Tokens

| Token | Format | Lifetime | Stored |
|---|---|---|---|
| Access token | JWT, HS256 pinned in code, header `typ: at+jwt`. Claims `iss` (`JWT_ISSUER`), `aud` (`JWT_AUDIENCE`, or `<JWT_AUDIENCE>-admin` for the admin API, [Admin session](#admin-session)), `exp`, `iat`, `nbf`, `sub` (user UUID), `jti`, `sid` (session family id), `amr` ([The `amr` claim](#the-amr-claim)), `auth_time` (the session's last proof of authentication in seconds since the epoch, [Step-up](#step-up)); no personal data | `auth.access_token_expire_minutes` (15), never past the end of its session family; `expires_in` in the response says the actual value | not stored |
| Refresh token | opaque, 32 random bytes (urlsafe) | `auth.refresh_token_expire_days` (30), never past the end of its family: `auth.session_max_lifetime_days` (90) after the login | SHA-256 hash in `sessions`, Postgres only; cookie, see [The refresh cookie](#the-refresh-cookie) |
| Email token | opaque, random (`token_urlsafe(32)`) | password reset 1 hour; verification and email change 24 hours | SHA-256 hash in `email_tokens` |
| Login challenge | opaque, random (`token_urlsafe(32)`) | `auth.login_challenge_ttl_seconds` (300), single use, at most `auth.login_challenge_max_attempts` codes | SHA-256 hash in `login_challenges` ([MFA](#mfa)) |

**Absolute session lifetime.** A login starts a session family that ends `auth.session_max_lifetime_days` later (`sessions.family_expires_at`). Every rotation copies that end unchanged and gives the new session `min(now + auth.refresh_token_expire_days, family end)`; a CHECK constraint makes sure no session expires after its family. An access token issued shortly before the family end expires with the family. A refresh after the family end is refused like any expired token (401 `invalid_refresh_token`), and the user must log in again. Active use therefore keeps a login alive for at most `auth.session_max_lifetime_days` ([OWASP Session Management Cheat Sheet, absolute timeout](https://cheatsheetseries.owasp.org/cheatsheets/Session_Management_Cheat_Sheet.html)). Both are runtime settings of `auth` ([runtime-config.md](runtime-config.md#declared-settings)), so an admin can change them without a restart. A family lifetime below the refresh lifetime is allowed: the `min` above cuts the refresh tokens short, which is the safe direction. A changed family lifetime applies to logins made after the change; a changed refresh lifetime to the next rotation.

Decoding reads the algorithm from a fixed list, never from the token. It requires `exp`, `iat`, `nbf`, `sub`, `jti`, `sid`, `iss`, `aud`, `amr` and `auth_time` (a positive whole number); `iss` must equal `JWT_ISSUER` and `aud` must equal the audience of the API exactly (`JWT_AUDIENCE`, or `Settings.admin_audience` on the admin API; a list is refused); the header `typ` must be `at+jwt` (explicit typing, RFC 8725 section 3.11 and RFC 9068), so no other JWT signed with the key passes as an access token; `sub` and `sid` must be UUIDs. A token without these claims, issued before they existed, gets 401 and the client refreshes. Access tokens are stateless and stay valid until they expire, with these exceptions: a deleted, deactivated or admin-locked user gets 401 at once (`CurrentUser` reads the user on every request), so does every token issued before the account's last password change or reset, and a forced password change restricts them at once ([Forced password change](#forced-password-change)). Revoking a session alone therefore ends refresh, not access tokens already issued.

**Access tokens after a password change.** `CurrentUser` (and `OptionalUser`) compares the token's `iat` with `users.password_changed_at` and refuses an older token with 401 `unauthorized` and `WWW-Authenticate: Bearer`, the answer of any invalid token; the log gets `auth.access_token_outdated` with the `user_id`. After a reset no session is left, so the user signs in again. After `PUT /users/me/password` the caller's own access token is refused too; its session is kept, so the client refreshes once and goes on with the new token. `iat` has whole seconds, so the change time is cut to whole seconds before the comparison (`iat < floor(password_changed_at)`): a token issued in the same second as the change is kept, even if it was issued up to one second before the change. Both values come from the application clock (`utcnow()` writes `password_changed_at`), so database clock skew does not matter; the API hosts' clocks must agree to within that second. The users module reads `iat` from `TokenData.issued_at`, which the core decoder (`decode_token` in `src/app/core/security.py`) fills after PyJWT has validated the claim: parsing the JWT again in a module would duplicate the core's token handling, so the core got this one additive field (owner decision, 2026-11-22, no ADR).

### The refresh cookie

| Attribute | Value |
|---|---|
| Name | `__Secure-refresh_token` outside `dev` and `unittest`; `refresh_token` there |
| `Secure` | outside `dev` and `unittest` (`Settings.plain_http_allowed`) |
| `HttpOnly` | always |
| `SameSite` | `Strict`: the frontend and the API run on the same site, so no cross-site request needs the cookie |
| `Path` | `<API_PREFIX>/auth`, so the browser sends it only to the auth routes |
| `Max-Age` | the remaining life of the token's session: `auth.refresh_token_expire_days`, never past the family's end |

Browsers accept a `__Secure-` cookie only with `Secure`, set from an https page, so no plain http page can plant or overwrite it. `__Host-` would need `Path=/` and widen the cookie's path. Chrome and Safari refuse `__Secure-` cookies on `http://localhost` (Safari refuses `Secure` cookies there at all), so dev and the tests keep the plain name without `Secure`. Every deletion (logout, logout-all, a refused refresh) sends the same name and attributes with `Max-Age=0`: a browser ignores the deletion of a `__Secure-` cookie without `Secure`. The name changed without a transition: a cookie under the old name is never read, and the user signs in again once.

## Flows

```
register ──▶ user + argon2id credential + VERIFY_EMAIL token ──▶ mail task
login    ──▶ rate limits (per address; per address and login name), then
             one lookup: the username ignoring case, or the email address normalized as at registration
             (a name that is neither counts as unknown), lock check, admission limiter (PASSWORD_HASH_CONCURRENCY), lock re-check,
             verify password (Argon2 in a thread pool; dummy verify for unknown or inactive users),
             success = conditional atomic UPDATE (refused once locked)
             ──▶ access token (15 min)
                 └▶ refresh token: sha256 → sessions (family_id, family end, device, ip), Postgres only,
                                   cookie __Secure-refresh_token (HttpOnly, SameSite=Strict, Path=<API_PREFIX>/auth)
                 (password_change_required: true → a restricted session until the password changes)
             with MFA: no session yet, a login challenge instead
             ──▶ POST /auth/login/mfa with a TOTP or recovery code ──▶ the tokens above
refresh  ──▶ atomic UPDATE ... RETURNING on the session row (not revoked, not expired)
         ├─ success: a new pair in the same family, never expiring after the family end
         ├─ the previous token within REFRESH_TOKEN_REUSE_INTERVAL_SECONDS, successor unused:
         │   a new pair once, the successor is superseded (a lost refresh answer)
         ├─ token otherwise rotated, superseded or revoked: reuse detected, the whole family is revoked
         │   (two concurrent refreshes of the same token: one wins, the other counts as reuse)
         └─ user inactive or admin-locked: refresh denied, family revoked
            (a timed lock does not affect refresh)
logout       ──▶ revoke the session if it is active (an already rotated token is reuse:
                 family revoked, 401, cookie cleared)
logout-all   ──▶ revoke every session of the user, clear the cookie (bearer required)
end session  ──▶ revoke one family of the user by its id (bearer required, no password)
password reset  ──▶ revoke all sessions, invalidate every open email token
password change ──▶ revoke all sessions except the caller's (`sid`), invalidate every open email token
```

A refresh that fails with 401 clears the refresh cookie (known issue 25).

**Login answers.** A wrong password, an unknown user and a locked or inactive account all get the same 401 `invalid_credentials`. A locked account waits a calibrated time instead of running Argon2, so the response time does not reveal the lock (known issue 17 for the remaining gap). `POST /auth/password/forgot` answers 202 for every address, also while the broker is down (known issue 23 for the timing gap). Above a rate limit both answer 429 `rate_limited` (see [Rate limits](#rate-limits)), the same for every username and address.

**Duplicate registrations.** Usernames are unique regardless of case (`Alice` and `alice` are one name) and keep the casing given at registration; login accepts any casing. A username consists of ASCII letters, digits, `-` and `_` only (the whole value; a trailing line break is refused with 422). A login name that does not match that pattern is treated as an unknown user without a database lookup, because PostgreSQL's `lower()` folds some non-ASCII letters onto ASCII ones (the Kelvin sign, U+212A, onto `k`). Two parallel registrations with the same username or email are decided by the unique index `uq_users_lower_username` and the constraint `uq_users_email`. The loser gets 409 `user_exists`, never 500.

### Refresh rotation

`refresh_session` (`src/app/modules/auth/service/sessions.py`, on the session crud of `users`) reads the token's owner and family without a lock (both columns never change), counts a live token against the family's limit ([Rate limits](#rate-limits)) and then takes the user lock ([Serialisation](#serialisation)). A revocation of this user (logout-all, password reset or change, admin lock) therefore waits until the successor session is committed and revokes it as well.

- **The gate** is one `UPDATE ... WHERE NOT is_revoked AND expires_at > statement_timestamp() RETURNING` (`rotate_session`): of several concurrent calls with the same token exactly one gets the row. No session expires after its family's end (a CHECK constraint), so the gate also refuses every token of an ended family. The consumed row is revoked as `rotated`, points at its successor (`replaced_by_id`, the id the caller gives the new session) and drops its IP address, user agent and device: it stays only for reuse detection, which needs none of them. The successor is written and committed in the same transaction.
- **The clock** is `statement_timestamp()` in the gate, in the reuse-interval gate and in the owner read's `live` flag, never `now()`: `now()` is the start of the transaction, which may lie long before a statement that waited on the user lock. `live` uses the gate's predicate, so it can turn false before the gate runs, never true.
- **A denied refresh** (user gone, inactive or admin-locked) revokes the family as `account_disabled`, never `rotated`, so a retry with the same cookie is a plain 401 and not a reuse signal. The revocation and its audit event are committed before the 401. A timed lock does not deny refresh.
- **Reuse.** A token revoked as `rotated` or `superseded` that comes back revokes its family (`reuse_detected`, RFC 9700 section 4.14.2), on refresh and on logout alike, except once within the [reuse interval](#reuse-interval). The revocation is committed before the 401.
- **Bulk revocations** (`revoke_user_sessions`, `revoke_family`) take the user lock first. `revoke_user_sessions`, and `revoke_family` with `skip_expired` (a user ending one session), revoke only active sessions (not revoked, not expired). An expired session cannot be refreshed any more, and leaving it alone keeps its `revoked_at` empty, so the cleanup's retention still counts from its family's end. `revoke_family` without it (reuse detection, a denied refresh) also revokes an unrevoked expired session. Reuse detection is unaffected: it looks only at the revoke reason.
- **Logout and the admin's session revocation** revoke one session only while it is active, under its owner's user lock, so a revoked session keeps its reason and time. A rotation in flight commits first; the admin then finds the session revoked as `rotated` with an active successor, and revokes the successor or locks the user.

### Reuse interval

When the server rotated a token but the answer never arrived, the client presents the previous token again. Within `REFRESH_TOKEN_REUSE_INTERVAL_SECONDS` (15, `0` switches it off) of its rotation, and while its successor is unused, that token gets a new pair in the same family instead of the family's revocation. One conditional `UPDATE` under the user lock decides, on the database clock like the gate (`statement_timestamp()`, so a refresh that waited on the user lock is judged when it runs, not when its transaction began): it revokes the successor as `superseded` (each rotated or superseded session points at the one that replaced it, `sessions.replaced_by_id`). It works once: afterwards the same token, the superseded successor and every older token are reuse and revoke the family. A thief who presents the stolen previous token first gets the pair; the real client's next refresh with the superseded successor then revokes the family (RFC 9700 section 4.14.2 has no such window; it is the price of not signing users out after a lost answer). Every tolerated use writes the audit event `refresh_reuse_tolerated`, increments `auth_refresh_token_reuse_tolerated_total` and logs `auth.refresh_reuse_tolerated`. Logout with the previous token stays reuse. Only the most recently rotated token of a family qualifies (an older one's successor is used already), and the superseded row drops its client data like a rotated one. Decided in [ADR 0015](adr/0015-refresh-token-reuse-interval.md).

### Managing sessions

A session, as the user sees it, is one login's rotation family: `GET /users/me/sessions` lists the public ones (admin sessions are not shown there) and `DELETE /users/me/sessions/{session_id}` ends one (module `users`, `service/sessions.py`). The session id is the `family_id`, which the access token carries as `sid`, so the list marks the calling session with `current: true`.

- **One item per live family.** Rotation and supersede revoke the predecessor in the same transaction as the successor's insert, under the user lock, so a family has at most one live row (not revoked, not expired). That row holds the client data of the last login or refresh (`ip_address`, `user_agent`, `device_name`; rotated rows drop them), and its `created_at` is the last activity. The sign-in time is the family's earliest `created_at`; the cleanup keeps the rotated rows of a family until it ended. The list pages along `family_id` (UUIDv7, so newest login first) on the partial index `ix_sessions_user_id_family_id_active` ([database.md](database.md#sessions-module-auth)). The user agent goes out unparsed; the client derives browser and system from it.
- **Ending one** calls `revoke_family(..., reason="user_revoked", skip_expired=True)` under the user lock and writes the audit event `users.session_revoked` (`{"reason": "user_revoked", "family_id": <family id>}`) in the same commit. No password is asked: the caller holds a valid access token of the same account, and ending a session only takes access away. If nothing was revoked (another user's family, an unknown id, a family already revoked or expired) the answer is 404 `session_not_found`, the same in every case, so it reveals nothing about other users' ids. A repeat answers 404 too, so the route takes no `Idempotency-Key`. At most 30 per 15 minutes per user.
- **Effect.** The family's refresh token stops working at once; an access token it issued stays valid until it expires (`auth.access_token_expire_minutes`), as after every revocation. Ending the calling session is allowed; `POST /auth/logout` does the same and clears the refresh cookie as well. Ending every session is `POST /auth/logout-all`.

### Pending email tokens

Every event that should end an intruder's hold on the account (password change, password reset, admin lock, admin deactivation) invalidates all open email tokens of the user, in the same commit as the session revocation. `POST /auth/email/verify` refuses a token of an inactive or admin-locked account with the same 400 `token_invalid` as an unknown one, and closes it (`invalidated_at`, never `used_at`), so lifting the block later does not revive a link that may be in the wrong hands, and a retry gets `token_invalid` again instead of `token_used`, which would reveal the block. `POST /auth/password/forgot` creates no token and sends no mail for an inactive or admin-locked account, only a `password_reset_requested` audit event (`email_sent: false` and the reason); its mail always goes to the stored address, never to the request input. The redemption of an email change closes the open reset tokens, whose links went to the old address, in the same commit.

**A reset for a blocked account.** After the redemption the reset takes the user lock (`email_tokens` before `users`) and refuses an inactive or admin-locked account like `POST /auth/email/verify`: it rolls back, closes the token (`invalidated_at`) and answers 400 `token_invalid`; the hash and the flags stay.

**Token errors.** `POST /auth/password/reset` and `POST /auth/email/verify` answer a refused token with 400 and one of three codes. The atomic redemption (`consume_email_token`) stays the only gate; after it refused, a plain read (`get_email_token_state`) names the reason:

| Code | When |
|---|---|
| `token_used` | the token itself was redeemed, also by a parallel request that won the redemption |
| `token_expired` | its `expires_at` has passed (database clock); wins over a closure, because the holder can tell it from the mail's date |
| `token_invalid` | everything else: unknown (an older mail's link of a re-keyed token included), of another purpose (a verification link on the reset, or the reverse; its state is not revealed), replaced by a newer request, closed by the redemption of another link of the same purpose, by a password change or reset, by an admin lock or deactivation, created before the last password change, or its account is blocked |

One code for every closure keeps the answer from telling the holder of a link anything about the account. The log event `auth.email_token_refused` records the real reason (`unknown`, `other_purpose`, `used`, `expired`, `closed`, `account_blocked`) with the `user_id` when known.

**Email tokens die with a password change.** An email token of any purpose whose `created_at` is not after the owner's `users.password_changed_at` is refused (400 `token_invalid`, or `token_expired` once it has expired), and the worker does not mail it. This covers a token the change could not invalidate because its request had not committed yet. The condition sits in the atomic redemption (`consume_email_token`), in the reset's pre-check and in the worker's token lock, as a plain sub-select on `users` that takes no lock, so the lock order stays as documented. The token is refused, not marked: the condition can never become true again, and the cleanup deletes it after expiry. `created_at` of an email token is written from the application clock (`utcnow()`), like `password_changed_at`; a tie counts as before the change (fails safe), and a token requested even a millisecond after the change works. The worker's re-keying keeps the row and its `created_at`, so a token requested after a change is not affected by when the mail goes out. An email change also checks the credential version under the user lock before it commits its token: if a reset or password change committed after its password confirmation, it creates no token and answers 400 `wrong_password` (no failed attempt counted, a `login_failed` audit event, log `auth.email_change_credentials_changed`). The two rules together close the race between an email change confirmed with the old password and a reset: either the request sees the reset and creates nothing, or the reset takes the user lock after the token was committed and stamps a later `password_changed_at`.

## Password checks

Password login (`authenticate_user`) and the confirmation of the current password before a password or email change (`confirm_password`), both in `src/app/modules/users/service/credentials.py`, share the failure counter, the timed lock and the timing rules.

### Login steps

`authenticate_user` runs these steps in this order. Every refusal is the same 401 `invalid_credentials`.

1. **Find the user.** The `username` field takes the username or the account's email address (`parse_login_name` in `users/schemas.py`). A username never contains `@`, so the two never overlap and one lookup suffices: a username ignoring case, or an address normalized like `NormalizedEmail` at registration (lower case, Unicode normalization), so `Alice@Example.COM` finds `alice@example.com`. An unverified address signs in too: the password is needed anyway, and the address belongs to the account (owner decision 2026-12-19). A name that is neither, an unknown username and an unknown address count as unknown, cost the same dummy verify and get the same 401; a name outside the username pattern is never looked up as a username ([Duplicate registrations](#flows)). Username and address are two names of one account: the failure counter and the lock are the account's, so switching between them buys no extra guesses, while the rate limit per address and login name counts each name apart (every spelling of one address shares its count).

   **Login method.** Every audit event and log line of a password login names how the account was named, never the name: `login_method` `username` or `email` in the details of `auth.login_success`, `auth.login_password_verified`, `users.login_failed` and `users.account_locked` (context `login`), and in the logs `auth.login_success`, `auth.login_mfa_required`, `auth.login_failed`, `auth.login_attempt_locked_account`, `auth.login_attempt_inactive_account`, `auth.login_credentials_changed` and `auth.login_attempt_unknown_user` (there also `invalid` for a name that is neither). An account with MFA keeps the method on its login challenge (`login_challenges.login_method`), so the MFA step's `login_success` and `login_failed` (reason `wrong_mfa_code`) carry it too.
2. **Refuse or lift a lock**, only when `is_locked` is set. An active lock is refused: its `login_failed` audit event is committed, then the request waits instead of running Argon2. An expired timed lock is lifted by a conditional `UPDATE` (`clear_expired_lock`: only while it is still expired, judged on the application clock like `User.is_lock_active`), so a lock a parallel guess committed after the check is never erased; a lift writes `account_unlocked`. The transaction is committed before the password check: the `UPDATE` holds the user row lock, which must not last over Argon2, and the lift stays whatever this attempt's outcome.
3. **Refuse an inactive account** with a dummy verify.
4. **Check the password under the admission limiter.** After the wait for a slot the lock state is read again from the database, not from the cached `User`: guesses evaluated meanwhile may have locked the account. Locked meanwhile: the audit event is committed, and the wait runs after the slot is released. Otherwise the hash and its version (`password_changed_at`) are read in one statement and verified; a missing credential costs a dummy verify. A wrong password is counted ([Counting failures](#counting-failures)) and committed before the slot is released.
5. **Record a failure** after the limiter: `auth_login_failures_total`, the log `auth.login_failed`, and either the lock (by the one request that reached the threshold: `account_locked` and the outbox message of the notice committed together) or a `login_failed` audit event, committed before the refusal.
6. **Record the success** with one conditional `UPDATE ... RETURNING` (`record_successful_login`) that resets the counters and sets `last_login_at`, unless a lock or a password change was committed while the password was verified ([Serialisation](#serialisation)). Such a refusal writes a `login_failed` audit event (reason `account_locked` or `password_changed_meanwhile`). On success the written values are mirrored into the loaded `User` without marking it dirty (`set_committed_value`), so a later flush cannot write them a second time, and the `login_success` audit event is committed with them.
7. **Rehash** an outdated Argon2 hash after that commit, so the user row lock does not last over hashing. Best effort, in a savepoint: a failure keeps the old hash and the login goes on, and rolling back the whole session would expire the `User` the login returns. Only the verified hash is replaced, so a newer password is never overwritten.

### Timing

Every refusal takes about as long as one Argon2 verify, so the answer time does not tell whether the account exists, is inactive or is locked (known issue 17 for the remaining gap):

| Case | Cost |
|---|---|
| unknown user, inactive account, no password credential | a dummy verify (`equalize_password_timing`) |
| locked account, at the first check or the re-check | a calibrated wait (`wait_like_password_verify`) instead of Argon2, also for the correct password; it never holds an admission slot |
| wrong password | the real verify |
| locked or password changed during the verify | nothing extra: the real verify ran already |

### Burst safety

Each process admits at most `PASSWORD_HASH_CONCURRENCY` password evaluations at a time. A login re-reads the lock state after it is admitted, and a failure is committed before its slot is released, so guesses queued behind the one that locked the account are refused without an Argon2 evaluation. A successful login is one conditional atomic `UPDATE`: no login succeeds once a lock is committed. An expired timed lock is lifted by a conditional `UPDATE` as well, so a lock committed by a parallel guess after the check is never erased. With N processes the bound is N × `PASSWORD_HASH_CONCURRENCY`. The [rate limits](#rate-limits) run in front of all of this and are the main control.

### Counting failures

`register_failed_login` counts a wrong password in one `UPDATE ... RETURNING`: the increment happens in the database, so parallel failures cannot overwrite each other (no lost update). At `users.login_max_attempts` it sets the timed lock, but only on an account that is not locked yet, so an indefinite admin lock (`locked_until` NULL) is never weakened. An expired timed lock counts as no lock, and the failure is the first of a new series: only a successful login clears an expired lock, so without this, wrong confirmations after a lock ran out would count on past the threshold with the old `locked_until` and never lock again. Exactly one failure sets the lock, and the `UPDATE` returns whether this one did (the new `locked_until` equals `now()` plus the lock time, and `now()` is fixed per transaction); that failure records the lock (`account_locked` audit event, `auth_lockouts_total`, the lock notice). Comparing the count with the threshold instead would miss the lock when an admin lowers `users.login_max_attempts` below a running count. The threshold and the lock time are runtime settings, read at each failure ([runtime-config.md](runtime-config.md#declared-settings)). A user deleted meanwhile counts as no attempt.

### Password confirmation

A wrong current password on `PUT /users/me/password` or `PUT /users/me/email` increments the same failure counter (`users.login_max_attempts`) and sets the same timed lock as failed logins, with `login_failed` and `account_locked` audit events (`context` `password_confirmation`, actor the user). As after a login lockout, sessions stay valid; while the lock lasts, both endpoints answer 400 `wrong_password` even for the correct password, and the password login answers 401. A correct password resets the counter, except on an account with a confirmed second factor: there only a correct code resets it ([MFA](#sign-in)). An expired timed lock counts as no lock, so wrong confirmations after a lock ran out start a new series.

`confirm_password` reads the lock state first: on a locked account it commits a `login_failed` event (reason `account_locked`), waits like a verify and refuses. A wrong password is counted like a login and committed with its audit event or the lock. A correct one resets the counter with a conditional `UPDATE` (`reset_failed_logins`), so a lock a parallel wrong guess committed meanwhile still wins (400 `wrong_password`, without a wait: the verify ran). The reset is committed before the caller goes on: that releases the user row lock before the caller hashes a new password or touches `email_tokens` (lock order `email_tokens` → `users`). It returns the credential version read with the verified hash, which the password and email change compare under the user lock ([Serialisation](#serialisation)).

### The new password must differ

`PUT /users/me/password` and `POST /auth/password/reset` refuse the current password as the new one with 400 `password_unchanged`, and change nothing. The change compares the two plaintexts after the current password was verified (no second Argon2) and before any write, so the refusal commits nothing and keeps no idempotency key: the corrected request runs, also with the same key. The reset verifies the new password against the stored hash after hashing it and before it redeems the token, so no row lock lasts over Argon2 and the link stays valid for a corrected attempt; every valid link runs this verify, so a match takes as long as a mismatch. The hash it compares with is still the current one when the redemption succeeds: a change committed after the token was created makes the redemption refuse the token. The reset's refusal follows the commit of its read phase, so with an `Idempotency-Key` it is stored and replayed to the same request; a corrected form is a new request and takes a new key, as every changed form does.

## Forced password change

The admin action "Force password change" sets `users.password_change_required` ([ADR 0016](adr/0016-forced-password-change-as-restricted-session.md)). The account becomes a restricted session at once, also for access tokens already issued; its sessions stay. The flag sits on `users`, not on the credential, so `CurrentUser` checks it without a query.

- Login succeeds and answers `password_change_required: true` (top level and in `user`); `GET /users/me` shows it too, so a client finds out after a reload.
- `CurrentUser` answers 403 `password_change_required` on every route that uses it, in every module, after its 401 checks (an outdated token is still a 401 first, so the client refreshes). FastAPI resolves the shared dependency once per request, so `CurrentUser` and `CurrentUserAllowPasswordChange` cost one query together.
- Allowed: `GET /users/me`, `PUT /users/me/password` and `POST /auth/logout-all` (through `CurrentUserAllowPasswordChange`, used by these built-in routes only), refresh and logout (cookie only), and the token routes (no user).
- `by_user` resolves the strict `CurrentUser`: a route whose only use of the user is its rate-limit key refuses a restricted account with 403 too, before counting and before the idempotency guard. The password change counts with the internal `by_user_allow_password_change`.
- The new password must differ from the current one, on every change and reset (400 `password_unchanged`), so the restriction cannot be ended without a change.
- `OptionalUser` returns None for a restricted account: it is served as anonymous.
- The idempotency scope of `Idempotent` treats it as anonymous too, with the other checks of `OptionalUser`: a replay skips the route's `CurrentUser`, so it must never hand a restricted session an answer stored before the restriction. `PUT /users/me/password` uses `IdempotentAllowPasswordChange`, which keeps the user scope, so a retry after a lost answer (after the change cleared the flag) replays the 204.
- A password change or reset clears the flag in the statement that writes `password_changed_at`. The admin action sets it only when the account has a password credential. It does not invalidate a pending email-change token: it is not a revocation, the restricted account cannot request a new change, and the password change that ends the restriction invalidates every open email token ([ADR 0016](adr/0016-forced-password-change-as-restricted-session.md)).

## MFA

An account can add multi-factor authentication (MFA): an authenticator app (TOTP, RFC 6238) with ten recovery codes. The setup, the removal and the code check are in `users` (`src/app/modules/users/service/mfa.py`, routes in `router/mfa.py` under `/users/me/mfa`); the MFA step of the sign-in is in `auth` (`src/app/modules/auth/service/mfa_login.py`, route `POST /auth/login/mfa` in `router/login.py`). The decision and the rejected options are in [ADR 0031](adr/0031-second-factor-totp-and-login-challenge.md).

### Setup

1. `POST /users/me/mfa/totp` confirms the current password like a login ([Password confirmation](#password-confirmation)), then takes the user lock and writes a pending row in `mfa_methods`. An earlier pending row of the method is replaced. It returns the base32 secret and the `otpauth://totp/<issuer>:<username>?secret=...&issuer=...` URI (issuer `TOTP_ISSUER`, else `APP_NAME`). The frontend renders the URI as a QR code; the server sends no image. An existing confirmed TOTP method answers 409 `mfa_method_exists`.
2. `POST /users/me/mfa/totp/confirm` checks one code of the app against the pending secret under the user lock. A wrong code answers 400 `wrong_mfa_code` and is not counted towards the account lock, because the method is not active yet; the per-user rate limit bounds it. A right code:
   - revokes every other session of the user (`mfa_enabled`), because they were signed in with the password alone; the caller's session family (`sid`) stays, with its `amr` unchanged;
   - confirms the method and stores the code's step;
   - creates ten recovery codes unless unused ones exist, and returns them once;
   - writes the audit event `users.mfa_enabled` and the outbox message of the notice mail;
   - commits all of this together.

A setup never confirmed is deleted by the cleanup after a day. The secret is stored encrypted ([Secrets at rest](#secrets-at-rest)). Until the confirmation the account signs in with the password alone.

### Sign-in

```
POST /auth/login (password form)
  ├─ no confirmed MFA method: tokens + refresh cookie, amr ["pwd"]                  (unchanged)
  └─ confirmed MFA method:    200 {mfa_required: true, challenge_token, expires_in, methods}
                          no cookie; login_challenges row (SHA-256 of the token, password_changed_at,
                          login_method)
POST /auth/login/mfa {challenge_token, method, code}
  ├─ gate: UPDATE login_challenges SET attempts = attempts + 1
  │        WHERE token_hash = … AND consumed_at IS NULL AND expires_at > statement_timestamp()
  │          AND attempts < auth.login_challenge_max_attempts RETURNING …   → none: 401 login_challenge_invalid
  ├─ user lock; inactive, locked (timed or admin), or password changed since the password step
  │                                                                   → 401 login_challenge_invalid
  ├─ wrong or spent code → failure counter + users.login_failed (reason wrong_mfa_code), commit
  │                                                                   → 401 invalid_mfa_code
  └─ right code → challenge consumed, counter reset, auth.login_success {mfa, login_method}, session, commit
                   → LoginResponse + refresh cookie; amr ["pwd","otp","mfa"] or ["pwd","mfa"]
```

- **Answers.** `POST /auth/login` has two answer shapes, told apart by `mfa_required`. `methods` lists what the challenge accepts: the confirmed MFA methods, plus `recovery_code` while unused codes remain. A client sends one of them as `method`.
- **The password step keeps the failure counter.** It checks what the success `UPDATE` of a plain login checks (no lock, credential version unchanged; [Login steps](#login-steps)), writes the challenge and the audit event `auth.login_password_verified`, and commits. It does not reset `failed_login_attempts`: otherwise every correct password would buy `users.login_max_attempts` - 1 more code guesses. For the same reason a correct password confirmation (`PUT /users/me/password`, `PUT /users/me/email`, the MFA routes) leaves the counter alone on such an account. Only a correct code resets it: the completed MFA step, a removal or new recovery codes. Repeated locks still allow guesses over time (known issue 43).
- **A login overtaken by a change.** The password step commits its success and decides "no MFA" before the session is written, and may rehash in between. A password-only session is therefore written only after a check under the user lock: if the password changed or was reset, the account was blocked, or TOTP was confirmed in between (each of them revokes the sessions it sees), the login gets 401 `invalid_credentials` and the log `auth.login_overtaken` with the `reason`.
- **A wrong code counts like a wrong password**: the same counter, the same timed lock at `users.login_max_attempts`, the same lock notice ([Counting failures](#counting-failures)). The audit events (`users.login_failed`, `users.account_locked`) carry `context` `login` and `reason` `wrong_mfa_code`. With the defaults (5 attempts per challenge, a lock at 5 failures) one challenge reaches the lock.
- **A challenge** lives `auth.login_challenge_ttl_seconds` (300) on the database clock, takes at most `auth.login_challenge_max_attempts` (5) codes and works once. Its gate is one conditional `UPDATE`, like the refresh gate. A refused challenge is never told apart: the client starts the sign-in again.
- **Codes.** A TOTP code is accepted for the current step and one step either side (30 s each). A conditional `UPDATE` on `mfa_methods.last_used_step` refuses the step of the last accepted code and every earlier one, so a code works once even within its window (RFC 6238 section 5.2). A recovery code is ignored for case, hyphens and spaces, and reads I and L as 1 and O as 0. One conditional `UPDATE` marks it used. Every step of the window is compared in constant time.
- **A recovery code sign-in** publishes `auth.recovery_code_used`, and the user gets a notice mail.
- **Forced password change.** An account with `password_change_required` passes both steps and gets the restricted session ([Forced password change](#forced-password-change)).

### The `amr` claim

Every access token carries `amr` (RFC 8176), and `decode_token` refuses a token without it or with anything but a list of one to eight short names. The value belongs to the login and is stored in `sessions.amr`. Every rotation copies it to the successor, like `family_expires_at`, so a refreshed token proves what the login proved:

| Sign-in | `amr` |
|---|---|
| password | `["pwd"]` |
| password and TOTP code | `["pwd", "otp", "mfa"]` |
| password and recovery code | `["pwd", "mfa"]` |

`mfa` means "a second factor was shown". Platform permissions require it ([permissions.md](permissions.md#checking)). Enabling TOTP does not upgrade the calling session: it keeps `["pwd"]` until the next sign-in.

### Removal and new recovery codes

`DELETE /users/me/mfa/totp` and `POST /users/me/mfa/recovery-codes` need the current password (confirmed like a login) and a code. The code is `method` plus `code` and may come from any MFA method of the user or be a recovery code. A correct code resets the failure counter; a lock committed meanwhile refuses the change with 400 `wrong_password`. A wrong code answers 400 `wrong_mfa_code`. It counts towards the account lock (`context` `mfa_confirmation`) and is committed before the refusal. Without TOTP the removal answers 404 `mfa_method_not_found`, and new recovery codes without any MFA method 400 `mfa_not_enabled`. Removing the last MFA method also deletes the recovery codes and sends a notice. While the user holds a platform role, now or scheduled, the last method cannot be removed: 409 `platform_role_requires_mfa`, answered after the password is confirmed and before the code is checked ([permissions.md](permissions.md#the-second-factor)). New recovery codes replace every earlier one. The admin action "Remove MFA" ([Admin panel](#admin-panel)) is the way out for a user who lost both the app and the codes.

The DELETE route takes its proof in a JSON body. None of the MFA routes is `Idempotent`: their answers carry a secret, recovery codes, or a session, and a replay would hand them out again or skip spending a code.

### Secrets at rest

The TOTP secret must be readable by the server, so it is encrypted rather than hashed: AES-256-GCM under `TOTP_ENCRYPTION_KEY` (base64 of 32 bytes; the startup guard refuses the public dev default). Each encryption uses a random 96-bit nonce. The associated data is `<user_id>:<method_id>`, so a ciphertext copied onto another row does not decrypt. The stored form is `v1:<base64(nonce ‖ ciphertext ‖ tag)>`; the version names the key for a later rotation. A changed or lost key makes every stored secret unreadable, and sign-ins with TOTP fail with 500 until the key is restored. Keep the key with the other secrets in the backup. Recovery codes and challenge tokens have 80 and 256 random bits; only their SHA-256 hashes are stored.

### Adding a method

SMS and email codes are planned, not built. A new method:

- adds a value to `MfaMethodType` (`users/models.py`), with a migration that replaces the CHECK constraint;
- adds the same value to `MfaCodeMethod` (`users/schemas.py`);
- adds its setup routes in `users/router/mfa.py`;
- adds a step that sends the code at sign-in, storing the code's hash with the challenge;
- adds a branch in `check_code` (`users/service/mfa.py`).

`mfa_methods.target` holds the phone number or the address. The answers already list methods (`methods`, `enrollable_methods`), so clients that read them need no change.

## Admin session

The admin API (`<API_PREFIX>/admin/*`, every module's `AdminContribution.router`) takes only admin access tokens; the decision is [ADR 0021](adr/0021-admin-session-audience-and-step-up.md). The admin sign-in is the public one with the audience `admin` (`src/app/modules/auth/service/admin_session.py`, the router files `admin_login.py`, `admin_refresh.py`, `admin_logout.py` and `admin_step_up.py`).

| | Public | Admin |
|---|---|---|
| Routes | `/auth/login`, `/auth/login/mfa`, `/auth/refresh`, `/auth/logout` | `/admin/auth/login`, `/admin/auth/login/mfa`, `/admin/auth/refresh`, `/admin/auth/logout`, `/admin/auth/step-up` |
| Access token `aud` | `JWT_AUDIENCE` | `<JWT_AUDIENCE>-admin` (`Settings.admin_audience`) |
| Accepted by | `CurrentUser`, `OptionalUser`, `Idempotent` | `admin_access`, `AdminUser`, `AdminIdempotent`, `require_platform_permission` |
| Sign-in | password, then the MFA step if the account has a factor | password, then always the MFA step; only with a platform role held now and a confirmed second factor |
| Family end | `auth.session_max_lifetime_days` (90 days) | `ADMIN_SESSION_MAX_HOURS` (8 hours) |
| Idle timeout | none | `ADMIN_SESSION_IDLE_MINUTES` (10) without a sign-in, refresh or step-up |
| Access token lifetime | `auth.access_token_expire_minutes` (15) | `ADMIN_ACCESS_TOKEN_EXPIRE_MINUTES` (5), less than the idle timeout |
| Refresh cookie | `refresh_token`, `Path=<API_PREFIX>/auth` | `admin_refresh_token`, `Path=<API_PREFIX>/admin/auth` |
| `sessions.audience`, `login_challenges.audience` | `user` | `admin` |

```
POST /admin/auth/login (password form)
  ├─ the password check of the public login (rate limits, lock, Argon2, counter)
  ├─ no platform role now, or no confirmed second factor
  │     → 401 invalid_credentials, the answer of a wrong password; no failed attempt counted;
  │       audit auth.admin_login_failed {reason: no_platform_role | no_mfa}
  └─ 200 {mfa_required: true, challenge_token, expires_in, methods}, login_challenges row with audience admin
POST /admin/auth/login/mfa {challenge_token, method, code}
  ├─ the gate and checks of POST /auth/login/mfa, for a challenge of audience admin only
  ├─ under the user lock: no platform role any more → 401 login_challenge_invalid,
  │       audit auth.admin_login_failed {reason: no_platform_role, step: mfa}
  └─ right code → auth.admin_login_success, admin session (auth_time = now, family end = now + 8 h)
                   → LoginResponse + cookie admin_refresh_token
```

- **The guard.** `admin_access` (core, `src/app/core/contract/admin.py`) runs first on every route of a module's admin router: no bearer token, an invalid one or a token of the public API get 401 `unauthorized` with `WWW-Authenticate: Bearer`, without a database query. `AdminUser` (module `users`) then reads the account like `CurrentUser` (401 for a deleted, deactivated or admin-locked account or an outdated token, 403 `password_change_required`; the password is changed in the public API) and requires `mfa` in `amr`. A public route refuses an admin token with 401, because it checks the other audience.
- **The audience separates everything.** The refresh, the logout and the MFA step filter `sessions` and `login_challenges` on their audience. An admin cookie presented to `POST /auth/refresh` is unknown there (401 `invalid_refresh_token`, nothing revoked), and the reverse; a public challenge at `POST /admin/auth/login/mfa` gets 401 `login_challenge_invalid`, and the reverse. The two cookies also have different names and paths, so a browser never sends one to the other's routes.
- **Refresh** rotates like the public one ([Refresh rotation](#refresh-rotation), [Reuse interval](#reuse-interval)) and copies `auth_time`, `amr` and the family end; it never extends the 8 hours. Under the user lock and before the rotation it ends the session (revokes the family, audit event `auth.session_revoked` with actor `system`, log `auth.admin_session_ended`, 401 `invalid_refresh_token`, cookie cleared) in two cases:
  - **idle** (`admin_idle_timeout`): the presented live row's last issuance, `greatest(created_at, auth_time)` on the database clock, lies more than `ADMIN_SESSION_IDLE_MINUTES` back. A sign-in and every refresh write a new row (`created_at`), and a step-up renews `auth_time`, so all three count as activity. An active client refreshes when its 5-minute access token runs out, well inside the window. The cookie's `Max-Age` is not cut to the window: a step-up does not rewrite the cookie, and the server-side check is the control ([ADR 0021, amendment](adr/0021-admin-session-audience-and-step-up.md#amendment-2026-12-19-idle-timeout));
  - **no platform role** (`platform_role_ended`): the user holds no platform role any more.
- **Ending it.** `POST /admin/auth/logout` revokes the admin session of the cookie and leaves the public session alone. Logout-all, a password change or reset, an admin lock, a deactivation and "Remove MFA" revoke admin sessions as well: those revocations do not look at the audience.
- **Rate limits** are their own policies with the public values: `auth.admin_login.ip` (20 a minute), `auth.admin_login.ipv6_48` (100 a minute), `auth.admin_login.ip_username` (10 per 15 minutes), `auth.admin_login_mfa.ip` (20 a minute), `auth.admin_refresh.ip` (60 a minute) and the per-family refresh limit; the step-up has `auth.step_up.user` (10 per 15 minutes per admin).
- **Not in OpenAPI.** The admin routes are mounted with `include_in_schema=False` (ADR 0020); the frontend contract is in [ADR 0021](adr/0021-admin-session-audience-and-step-up.md) and the route docstrings.

## Step-up

A `sensitive` permission ([permissions.md](permissions.md#declaring-permissions)) needs a second factor shown within the last `STEP_UP_MAX_AGE_MINUTES` (5). `require_platform_permission` checks it after the permission: `auth_time` of the admin token older than that gives 403 `step_up_required` (log `auth.step_up_required` with the `user_id` and the permission; not counted in `authz_denied_total`). The refusal comes before `AdminIdempotent`, so the request stored no key, and the client retries it with the same `Idempotency-Key` after the step-up.

`POST /admin/auth/step-up` with `{method, code}` (the methods of the MFA step):

1. takes the user lock; a deleted, deactivated or admin-locked account gets 401;
2. refuses an active timed lock with 400 `wrong_mfa_code` without checking the code (no oracle while locked);
3. sets `auth_time` of the family's live admin session to now (`renew_auth_time`, in the lock order `users` → `sessions` → `mfa_methods` → `mfa_recovery_codes`); without a live session, 401: the session ended;
4. checks the code; a wrong or used code rolls the new `auth_time` back, counts like a wrong password (`users.login_failed`, `context` `step_up`, the same lock and lock notice) and answers 400 `wrong_mfa_code`, never 401, so a client does not refresh and replay it;
5. a right code resets the failure counter, writes `auth.step_up` (`{"mfa": <method>}`), publishes the recovery-code notice for a recovery code, commits, and answers 200 with a new access token of the same session (`sid` unchanged, the new `auth_time`). The refresh cookie stays; later refreshes copy the new `auth_time`.

Not `Idempotent`: the answer carries a credential.

## Admin user management

The users admin API under `<API_PREFIX>/admin/users` (module `users`: `service/admin_users.py` for the reads, `service/admin_actions.py` for the actions, one router file per route) lets platform staff see and change accounts. It needs an admin access token ([Admin session](#admin-session)) and the platform permissions the module declares:

| Permission | Default roles | Routes |
|---|---|---|
| `users:user.read` | `admin`, `support` (and `superadmin`) | the list, the detail, the session list |
| `users:user.manage` | `admin` (and `superadmin`); sensitive, implies `users:user.read` | every action; needs a [step-up](#step-up) |

| Method | Path (under `/admin/users`) | Answer |
|---|---|---|
| GET | (the prefix itself) | `CountedPage[AdminUserListItem]` (`items`, `next_cursor`, `total`); `q` (1 to 100 characters, case-insensitive part of the username, email address or display name; `%`, `_` and the escape character count literally), `status` (repeatable, any of `active`, `deactivated`, `locked`, `unverified`, `password_change_required`; at most 5, a value twice counts once), `mfa` and `platform_role` (true or false), `role` (repeatable, any of the platform roles `superadmin`, `admin`, `support` held now; at most 3), `created_from`/`created_to` and `last_login_from`/`last_login_to` (RFC 3339 with an offset; `from` inclusive, `to` exclusive; a last-login bound never matches an account that has not signed in), `never_logged_in` (true or false; combinations: "List filters" below), `sort` (up to 3 keys `field:asc|desc` over `username`, `email`, `display_name`, `created_at`, `last_login_at`; empty values last; default newest first), `limit` (1 to 200 on this list), `cursor` ([module-features.md → Sorting and counting](module-features.md#sorting-and-counting)) |
| GET | `/{user_id}` | `AdminUserResponse`: the list fields plus `locked_until`, `failed_login_attempts`, `mfa_methods`, `recovery_codes_remaining`, `updated_at` and `manage_block` |
| GET | `/{user_id}/sessions` | `Page[AdminSessionResponse]`: the live sessions of both audiences, the fields of `GET /users/me/sessions` plus `audience` |
| POST | `/{user_id}/lock`, `/unlock`, `/deactivate`, `/reactivate`, `/force-password-change`, `/verify-email` | 200 `AdminUserResponse`, also when nothing changed |
| POST | `/{user_id}/password-reset` | 202; a reset link (1 hour) to the account's address, audit event `users.password_reset_sent`; 409 `account_unavailable` for a deactivated or admin-locked account; a timed lock (failed sign-ins) does not refuse, because the reset is the way out of it, as for `POST /auth/password/forgot` |
| DELETE | `/{user_id}/mfa` | 204; "Remove MFA" ([Admin panel](#admin-panel)); an account without MFA: 204, nothing changes |
| DELETE | `/{user_id}/sessions/{session_id}` | 204; ends one session family; 404 `session_not_found` |
| DELETE | `/{user_id}/sessions` | 204; ends every session, admin sessions included |

- **Guard rules.** Every action checks, under the user lock, in this order: the caller's own account gets 403 `own_account` (it is changed in the public API); an account that holds `superadmin`, now or scheduled, gets 403 `platform_account_protected` whoever asks (only the CLI changes those); an account with another platform role, now or scheduled, gets the same unless the caller holds `superadmin` now. The detail and every action answer carry `manage_block` (`own_account`, `platform_account_protected` or null) for the calling admin, so the frontend can disable what the API would refuse. The order of the refusals is the permission (`permission_denied`), the step-up (`step_up_required`), the account (`user_not_found`), then the guard.
- **The actor is named.** Every action passes the admin's user id (`actor_id`), so its audit event has the actor type `admin` and the admin's pseudonym. The sqladmin panel calls the same functions without an actor: no guard and no person (known issue 47).
- **A no-op commits.** An action that finds the account in the requested state ends its transaction with a commit, not a rollback, so the key row of `AdminIdempotent` survives and the answer is stored.
- **Limits.** `users.admin_action.user`: 60 actions a minute per admin. The reads have no limit of their own.
- **List filters.** Every filter given narrows the list (AND); the values of one repeated parameter (`status`, `role`) widen it (OR). Contradictions are a 422 `validation_error` at the parameter named, never an empty page: a range whose `from` is not before its `to` (equal is empty too, the range is half-open) at `query.created_to` or `query.last_login_to`, and `never_logged_in=true` with a last-login bound at `query.never_logged_in`. A time without an offset is a 422 at its parameter, an unknown `role` or `status` at `query.role.<n>` or `query.status.<n>`, too many values at `query.role` or `query.status`. `total` counts the matches of all filters. A cursor is bound to `sort` but not to the filters: with other filters it continues after the same row, as for `q` before.
- **Search cost.** `q` is a substring match on `lower(...)` with `LIKE`, a sequential scan of `users` (known issue 48). The time filters have no index either: measured on 200,000 users, a month of `created_at` or a week of `last_login_at` takes 14 ms (count and page); an index brings it to 1.5 to 4 ms, but the unfiltered count is a 9 ms scan anyway, and an index on `last_login_at` would make every login's update of `users` a non-HOT update (known issue 48).

## Two kinds of lock

| | Timed lock | Admin lock |
|---|---|---|
| Set by | `users.login_max_attempts` (5) consecutive failed logins or MFA codes | the admin action "Lock selected" |
| `users` columns | `is_locked` set, `locked_until` set (`users.login_lockout_seconds`, 900 s) | `is_locked` set, `locked_until` NULL (indefinite) |
| Password login | blocked | blocked |
| Existing sessions, access tokens, refresh | stay valid | access tokens get 401 at once; refresh is denied and the family revoked |
| Sessions | untouched | all revoked by the admin action |
| Ends | on its own when `locked_until` has passed | an admin unlocks |

A timed lock blocks only password login. Anyone who knows a username could otherwise trigger it and log that user out, so it must not end sessions. Source: `User.is_admin_locked()` and `User.is_lock_active()` in `src/app/modules/users/models.py`, used by `CurrentUser` in `src/app/modules/users/dependencies.py` and by `refresh_session` in `src/app/modules/auth/service/sessions.py`.

## Rate limits

The auth routes are rate limited in the app on Redis ([ADR 0013](adr/0013-rate-limiting-in-the-app-on-redis.md)); the policies and their values are listed in [api.md](api.md#limits). How they meet the flows above:

- **Login.** Two policies: 20 attempts a minute per client address (route dependency), and 10 per 15 minutes per client address and lower-case submitted username (`authenticate_form_user` in `src/app/modules/auth/dependencies.py`, before `authenticate_user`). Both are counted before the lookup, the lock check, the admission limiter and Argon2, so a refused attempt costs one Redis round trip and no hash, and the count is the same whether the account exists, is locked or not. The account lock still applies to every attempt that gets through: five failures lock the account long before the per-username limit (10) is reached, and the lock mail is unchanged. An IPv6 client is counted per /64; a third policy counts 100 attempts a minute per /48, so a client that rotates through the /64s of its site is bounded too (IPv4 clients are not counted by it).
- **Forgot password.** 5 requests per 15 minutes per client address, and 3 per hour per lower-case email address from any client, counted at the start of `forgot_password` before the account lookup. The second limit caps the reset mails one address can receive and the timing samples one address yields (known issue 23). IPv6 clients are also limited to 25 per 15 minutes per /48.
- **Refresh.** 60 per minute per client address, and 10 per minute per session family, counted in `refresh_session` after the token's family is read and before the user lock. Only a live token (not revoked, not expired) is counted: a rotated token is never refused with 429 but always reaches the reuse check, so whoever keeps the family's window full (a thief) cannot hide the victim's replay ([RFC 9700 section 4.14.2](https://www.rfc-editor.org/rfc/rfc9700#section-4.14.2)). A tolerated reuse within the reuse interval is not counted either; it happens at most once per rotation, and every rotation is counted. A refused refresh rotates nothing, takes no lock and leaves the cookie valid. An unknown token never reaches the family limit; it gets 401.
- **Reset and verification tokens.** 10 attempts per 15 minutes per client address on each of `POST /auth/password/reset` and `POST /auth/email/verify`. Tokens are 256-bit random values, so the limit guards the database, not the token.
- **Signed-in users.** The verification resend (3 per hour), the password and email changes (5 per 15 minutes) and the profile update (30 per minute) count per user (`by_user`). A request without a valid token gets 401 and is not counted. The password confirmation still counts towards the account lock. Mails are also limited per recipient, from all accounts together: 3 email-change links an hour to one new address, counted after the password check and before the address is looked up (the 429 does not tell whether it is registered), and 3 verification mails an hour to one address.

- **Admin panel.** The admin login counts 10 attempts per 15 minutes per client address before it compares the credentials; a refused attempt gets sqladmin's normal login failure and logs `admin.login_rate_limited`.

Keys hold no address, username or email in clear text, only an HMAC keyed from `JWT_SECRET_KEY`. When Redis fails the limits let requests through (fail-open), and each process skips Redis for 5 s after an error, so an outage adds about a second to one request per process every 5 s instead of to every request (known issue 31). `rate_limit_fail_open_total` and the log event `rate_limit.fail_open` show it, and the account lock and the admission limiter still work. `RATE_LIMIT_ENABLED=false` outside `dev` and `unittest` logs `rate_limit.disabled` at startup.

## Serialisation

Refresh and the bulk revocations (`revoke_user_sessions`: logout-all, password reset and change, admin lock and deactivation; `revoke_family`: reuse detection, denied refresh) first take a row lock on the user (`SELECT ... FOR NO KEY UPDATE` on `users`, `lock_user` in `src/app/modules/users/crud/login_state.py`). They queue per user, so a revocation always sees the successor session of a parallel refresh. The global lock order is `idempotency_keys` → `invitations` → `email_tokens` → `login_challenges` → `users` → `sessions` → `password_credentials` → `mfa_methods` → `mfa_recovery_codes` → `platform_role_assignments` (these three are only written under the user lock, so a removal that spends a recovery code before it deletes the factor cannot deadlock, and a platform role grant cannot pass the removal of the last factor, [permissions.md](permissions.md#platform-roles)) → `organizations` → `memberships` → `org_roles` → `org_role_permissions` → `org_role_changes` → `org_groups` → `org_group_members` → `org_role_assignments` → `dead_letters` → `job_dispatches` (the last two belong to the job tracking: a replay locks the dead letter, then inserts its dispatch row, [redis.md → Dead letters](redis.md#dead-letters); the module `organizations` takes user locks only when an invitation is accepted by token: it locks the invitation, then `users.verify_email_by_invitation` takes `email_tokens` and `users`, then the organization row; creating an invitation takes no organization lock and only a share lock on its role after the invitation rows; every other write of the module locks the organization row first, then in this order what it needs: the membership, the role (a holder limit, a transfer, a role edit or deletion), the role's ticked permissions and its history row, the group (an edit or deletion), the group's member rows, and last the assignments; [organizations.md](organizations.md#rules), [organizations.md → Invitations](organizations.md#invitations)); the key row of a request with `Idempotency-Key` is inserted before the service runs.

**The user lock** (`lock_user` in `src/app/modules/users/crud/login_state.py`) is `SELECT ... FOR NO KEY UPDATE` on the user row, held until the transaction ends. Every transaction that rotates or revokes refresh sessions takes it before it touches `sessions`, so they queue per user, and the next statement after the wait sees what the previous holder committed (READ COMMITTED takes a new snapshot per statement). `NO KEY UPDATE`, not `UPDATE`, leaves the `KEY SHARE` locks of foreign-key checks free: inserts into `sessions` for this user do not wait (the audit tables have no foreign key to `users`). `lock_and_get_user` returns the row read under the lock and overwrites a cached `User` with it (`populate_existing`). The conditional `UPDATE`s on `users` of the login (success, lock lift, failure count) and of the confirmation lock the row too; they are committed before any Argon2 work.

**The email-token lock.** The worker's re-keying locks the token row (`lock_open_email_token`, `FOR NO KEY UPDATE OF email_tokens`), so a redemption or invalidation of that token waits and then sees the new hash, and a token a committed change closed meanwhile is not returned. `email_tokens` comes first in the lock order, so a flow that closes a user's open tokens does so before it takes the user lock. The sub-selects that email-token statements run on `users` (creation time against `password_changed_at`), and the forced-change action runs on `password_credentials`, take no lock.

**Password changes end every other session.** A password reset or change writes the new hash, sets `users.password_changed_at` (the credential version), invalidates the open email tokens and revokes the sessions in one transaction; a reset redeems its token in the same transaction. A pending email change or verification started by whoever knew the old password ends there, and a failure before the commit changes nothing. A login reads the hash and `password_changed_at` in one statement before it verifies the password, and its success `UPDATE` requires `password_changed_at` to be unchanged; under READ COMMITTED, PostgreSQL re-checks a row that a concurrent transaction changed against the condition before it updates it, so a lock or password change committed while the login waited still wins. A password change confirms the current password the same way and writes the new hash only if `password_changed_at` is still the value read with the confirmed hash (every password write holds the user lock, taken with the session revocation, or for the rehash is conditional on the old hash, so a version still unchanged under the lock means no newer password exists); if a reset or another change committed in between, nothing is written and the request answers 400 `wrong_password` (no failed attempt counted, a `login_failed` audit event with reason `password_changed_meanwhile`, log `auth.password_change_credentials_changed`). A login that verified the old password while a reset or change committed is therefore refused with the usual 401 `invalid_credentials` and gets no session. It does not count as a failed attempt (the password was right when it was read); it writes a `login_failed` audit event (reason `password_changed_meanwhile`) and logs `auth.login_credentials_changed`. The login's rehash of an outdated Argon2 hash keeps `password_changed_at` (same password), replaces only the hash it verified, so it never overwrites a newer password, and is best effort: a failed rehash logs `auth.password_rehash_failed` and the login still succeeds.

**Transactions.** The crud functions never commit; each service function commits its use case with `await db.commit()`, and the outbox messages of its mails commit with it. Registration, for example, writes the user, the password credential, the verification token and both audit events in one commit. A few flows commit earlier on purpose:

- **Before a refusal.** A failed password (login or confirmation), a guess on a locked account, a denied refresh and a reused refresh token commit the counter, the lock, the revocation and the audit event before the 401 or 400 is raised, which would otherwise roll them back.
- **Before Argon2.** No row lock lasts over password hashing. Login commits an expired lock's removal before it checks the password, and commits the successful login before a rehash. Password confirmation commits the counter reset before the caller hashes the new password. A password reset first checks its token with a plain `SELECT` (an invalid token costs no Argon2), ends that read transaction with a commit (a rollback would discard the request's idempotency key), hashes the new password with no transaction open, and then redeems the token and writes everything else in one transaction; a token redeemed meanwhile gets 400 `token_used`, and a failure before the commit leaves the token open and the sessions intact.
- **Inside the limiter.** A failed login commits its counter before it leaves the admission limiter, so the guesses queued behind it see the lock.
- **Batches.** `auth.cleanup` commits after every batch (see Cleanup below).

**Idempotency keys.** Register, forgot password, reset, verify, resend and the password and email changes accept `Idempotency-Key` ([api.md](api.md#idempotency-keys), [ADR 0014](adr/0014-idempotency-keys-in-postgres-same-transaction.md)); login, refresh, the logouts, the MFA routes and the admin sign-in with its step-up do not, so no token, refresh cookie, TOTP secret or recovery code is ever stored or replayed. The key row commits with the flow's first commit, which decides what a retry with the same key sees:

- Forgot password commits at the same point on every path, also for an unknown address where nothing is written: the commit decides whether a parallel request with the same key gets 409 or a replay, so a later commit would tell unknown from known addresses.
- A refusal before any commit (a refused token in the reset's pre-check or on verify, a token of a blocked account, `user_exists`, `email_already_verified`, `password_change_required`) leaves no key; the retry runs again and answers alike.
- A refusal after an earlier commit is stored and replayed: a wrong current password (its failure counter is committed, so a retry does not count a second failure), `email_unchanged` and `email_taken` after the confirmation, a reset token redeemed during the reset's hashing (`token_used`), a reset with the current password (`password_unchanged`) or for a blocked account (`token_invalid`). `password_unchanged` on a password change refuses before any commit and keeps no key.
- The per-recipient limit of an email change refuses after the password confirmation committed: the 429 deletes the key, and a retry after `Retry-After` runs again (it confirms the password again).
- After `PUT /users/me/password` the caller's access token is outdated: a retry with it gets 401; after a refresh the same key replays the 204, also when the change ended a forced password change ([Forced password change](#forced-password-change)).

## Emails

All mails are sent by tasks in the worker. The templates and the sending are in `users` (`src/app/modules/users/service/mail.py`); each module has thin tasks for its own topics (`users/tasks.py`, `auth/tasks.py`). See [redis.md](redis.md) for the delivery guarantees.

**Token emails** (verification, password reset, email change; [ADR 0010](adr/0010-token-emails-rekeyed-in-the-worker.md)). The request writes the token row with the hash of a value that is never sent and, in the same transaction, an outbox message with only the token's id (`auth.email_token_issued` for registration, resend and forgot password, `users.email_token_issued` for an email change); the relay sends it to the worker after the commit ([outbox.md](outbox.md)). The worker locks that token, gives it a fresh value if it is still open, commits and mails an absolute link: `FRONTEND_URL` plus `FRONTEND_VERIFY_EMAIL_PATH` or `FRONTEND_RESET_PASSWORD_PATH`, plus `?token=…`. Every run (retry, redelivery) sets a new value, so only the latest mail's link works; the expiry stays as the request set it, so a late retry finds the token closed and sends nothing. A newer request closes the older tokens of its purpose, and redeeming a token closes every other open token of the same user and purpose. No token, address or username is stored in Redis.

The worker sends nothing when the token is no longer open (expired, redeemed, or closed by a password change, an admin action, a newer request or the redemption of another token of its purpose), for an inactive or admin-locked account, for an already verified address, or for an email change without a new address, and logs `email.not_sent` with a `reason` (`no_open_token`, `account_blocked`, `already_verified`, `no_new_email`, `mail_not_configured`). It invalidates a token skipped for the account's state, so a redelivery after the block is lifted does not mail a link requested while it was in place. Without a mail configuration it sends nothing and leaves the token alone. A sent mail logs `email.sent`. The audit events `email_verification_sent` and `password_reset_requested` record the request; the worker's log records whether a mail went out. A broker outage does not touch the request: the message waits in the outbox and goes out when the broker is back. The four mail tasks use the inbox, so a redelivered message sends no second mail; a retry after a failed send runs again.

| Topic | Payload | Task |
|---|---|---|
| `auth.email_token_issued` | `token_id` | `auth.send_token_email` |
| `auth.email_change_completed` | `token_id` | `auth.send_email_change_completed_notice` |
| `auth.recovery_code_used` | `user_id` | `auth.send_recovery_code_used_notice` |
| `users.email_token_issued` | `token_id` | `users.send_token_email` |
| `users.account_locked` | `user_id` | `users.send_account_locked_notice` |
| `users.email_change_requested` | `token_id` | `users.send_email_change_requested_notice` |
| `users.mfa_enabled` | `user_id` | `users.send_mfa_enabled_notice` |
| `users.mfa_disabled` | `user_id` | `users.send_mfa_disabled_notice` |

The module `organizations` mails invitations the same way (topic `organizations.invitation_created`, task `organizations.send_invitation`, [organizations.md → Token and mail](organizations.md#token-and-mail)). Redeeming an invitation by token also verifies a matching, unverified address: `users.verify_email_by_invitation` closes the open verification links and writes `users.email_verified` with `{"reason": "invitation"}`.

**Security notices.**

- The request that sets a timed lock (login, password confirmation or a wrong MFA code) publishes `users.account_locked`, and the worker mails the account's address: password sign-in is locked until `HH:MM UTC` (rounded up to the minute, with the date when the lock ends on another UTC day), and what to do if it was not the user. The login answer stays the uniform 401.
- The worker sends nothing when the lock has ended or became an admin lock, when the account is inactive or its address was never verified, or when a lock notice went out to this user in the last 24 hours (`email.not_sent`, `reason` `not_locked`, `admin_locked`, `account_inactive`, `unverified_address`, `recently_notified`). An unverified address may not belong to the user, and after an admin lock the mail would state a wrong end. A guessing attack can lock an account again every `users.login_lockout_seconds`; one mail a day tells the user without flooding the inbox or letting anyone who knows a username send that user mail at will. A sent notice sets `users.lock_notice_sent_at`, which alone counts for the 24 hours, and writes the audit event `users.account_locked_notice_sent` (actor `system`). An admin lock sends no mail.
- An email change notifies the old address twice: when it is requested, to the address the account had then (`previous_email` once this change is confirmed, otherwise the current address; a pending, expired or replaced token does not stop it, the request happened), and when it is confirmed, to `email_tokens.previous_email`, stored in the redemption's commit.
- The redemption checks the new address again (it may have been taken since the request; the unique constraint decides a race, and the loser gets 409 `email_taken` with everything rolled back) and closes the open reset tokens, whose links went to the old address, in the same commit. These mails carry no token, only a link to `FRONTEND_URL`, and are skipped for an inactive account.
- An MFA method set up or removed (by the user or the admin), and a sign-in with a recovery code, send a notice to the account's address (OWASP Multifactor Authentication Cheat Sheet). The worker skips a gone or inactive account and an unverified address (`email.not_sent`, `reason` `no_user`, `account_inactive`, `unverified_address`).
- Notices go only to verified addresses: an address nobody confirmed may belong to someone else, so `previous_email` is stored only when the old address was verified.
- A redelivery can send a notice twice; the mails carry no token, so a duplicate is harmless. The 24-hour throttle is check, send, record, and not atomic (known issue 27).

### Cleanup

`users.cleanup` runs daily at 03:00 UTC. It deletes email tokens whose latest timestamp (`expires_at`, and `used_at` or `invalidated_at` where set) lies more than `users.cleanup_retention_days` in the past, and sessions whose family end (`family_expires_at`, and `revoked_at` where later) lies that far in the past. Every session of a family, a rotated one included, therefore stays until its family has ended: a replayed rotated token is either found and revokes the family, or its family has ended and every token of it is refused anyway. Sessions are kept for up to `auth.session_max_lifetime_days` + `users.cleanup_retention_days` (120 days by default). A rotated session keeps no IP address, user agent or device: the rotation sets them to NULL, so only the active session of a family holds them, and the admin session view shows them empty for rotated rows. Deleting a token also deletes its `new_email` and `previous_email`. The task deletes in batches of 1000 rows, one transaction each, at most 100 batches per table and run (the log says `capped=true`; the next night continues), skips rows another transaction holds (`FOR UPDATE SKIP LOCKED`) and takes no user lock, so it never waits on a request. It also deletes MFA setups not confirmed within a day, and logs `users.cleanup_done` with `sessions_deleted`, `email_tokens_deleted` and `pending_mfa_methods_deleted`. `auth.cleanup` runs at the same time and deletes login challenges once they expired or were used (`auth.cleanup_done` with `login_challenges_deleted`). The audit trail is not touched; it has its own retention ([audit.md](audit.md#retention-and-erasure)).

Each batch is its own transaction: short row locks and a bounded amount of WAL per commit, also on a large first backlog. A batch takes milliseconds, so a run stays far below the broker's 600 s redelivery idle time, after which another worker would start the same run. A batch selects rows by `GREATEST` over their timestamps (PostgreSQL ignores NULL arguments) and repeats the condition on the first, NOT NULL column, so the planner uses that column's index, oldest rows first. The task is idempotent: a parallel or later run finds only what the first left.

## Admin panel

The sqladmin panel at `/admin` is mounted when `ADMIN_ENABLED` is true (unset means: only in `dev`). Its views (users and sessions from `users`, audit events, subjects and client data from the `audit` module) are read-only; sqladmin answers create, edit and delete with 403. Changes are actions that call users service functions (`admin_*` in `src/app/modules/users/service/admin_actions.py`, wired in `src/app/modules/users/admin.py`):

| Action | Effect |
|---|---|
| Lock selected | admin lock (indefinite); ends all sessions |
| Unlock selected | lifts the lock and resets failed logins |
| Deactivate selected | ends all sessions |
| Reactivate selected | the reverse |
| Force password change | sets `users.password_change_required`: a restricted session until the password changes ([Forced password change](#forced-password-change)) |
| Verify email | sets `users.is_email_verified` and closes open verification tokens; skips users verified already (audit event `users.email_verified`, details `{"reason": "admin"}`) |
| Remove MFA | deletes every MFA method and recovery code, ends all sessions and revokes the user's platform roles (reason `mfa_removed_by_admin`); skips users without MFA (audit event `users.mfa_disabled`, details `{"reason": "admin"}` plus the counts, `revoked_platform_roles` included; notice mail) |
| Revoke selected (sessions) | revokes the selected sessions |

Each user or session is one transaction in the lock order above, and each writes an audit event with the actor type `admin`. The service functions take the acting admin's user id (`actor_id`), which becomes the event's actor; the sqladmin panel has one shared login and passes none, so its events name no admin until ForwardAuth replaces that login (known issue 47). A row that no longer exists is skipped. There is no create or delete; account deletion is a later GDPR flow. CSRF protection: the session cookie is `SameSite=Strict`, `HttpOnly` and `Secure` outside `dev`/`unittest` (8 hours), and a Fetch Metadata guard answers 403 to every state-changing admin request without `Sec-Fetch-Site: same-origin` (`src/app/core/admin.py`, [ADR 0006](adr/0006-slim-admin-via-services.md)).

## Cross-site requests

`POST /auth/login`, `/auth/refresh`, `/auth/logout` and `/auth/logout-all` set or clear the refresh cookie, and so do `POST /admin/auth/login`, `/admin/auth/login/mfa`, `/admin/auth/refresh` and `/admin/auth/logout` for the admin cookie. A page on another site must not be able to call them in the user's browser. The danger is mainly login CSRF: the attacker signs the victim into the attacker's own account. The route dependency `SameSiteOnly` (`src/app/core/csrf.py`) runs before the rate limits and answers 403 `cross_site_request` unless one of these holds:

1. `Origin` is one of `CORS_ORIGINS`: a trusted frontend, even on another site. Outside `dev` and `unittest` the startup guard accepts only `https` origins there.
2. `Sec-Fetch-Site` is `same-origin` or `none` (the user typed the URL). Every other value is refused: `cross-site`, and also `same-site`, because a sibling subdomain (a status page, a tool host, a taken-over CNAME) is not trusted. A frontend on another origin of the same site passes through rule 1.
3. The request carries neither header. A spec-compliant browser sends `Origin` on every POST (WHATWG Fetch), so the client is not a browser and has no ambient cookie to abuse (curl, tests, server-to-server).

The rules refuse a browser that sends `Origin` without `Sec-Fetch-Site` (Safari before 16.4) from an origin outside the list. If the SPA is served from the API's own origin, list that origin in `CORS_ORIGINS` too, so such browsers can sign in.

Accepted risk: OWASP treats a request without both headers as unverified. A very old browser, or an extension that strips both headers, would pass rule 3. `SameSite=Strict` still keeps the cookie away from `/refresh` and `/logout` in that case, so only login CSRF remains.

## Security posture

Implemented:

- Argon2id with parameters from `Settings`, a thread pool with a concurrency limiter, rehash on login, and a dummy verify for unknown and inactive users.
- Account lockout after 5 failed logins for 15 minutes with an atomic counter, audit-logged, with a mail to the user (at most one a day). The admin lock is indefinite.
- Rate limits per client address, per address and login name (username or email address), per email address, per user and per session family, counted before any lookup or Argon2; keys stored only as HMACs ([Rate limits](#rate-limits)).
- A request body limit (`MAX_REQUEST_BODY_BYTES`, 413).
- An atomic refresh gate in Postgres; reuse of a rotated token revokes the family; refresh and bulk revocations are serialised per user.
- Session revocation on password reset (all) and password change (all except the caller's); `POST /auth/logout-all`.
- Tokens (refresh, email) are stored only as SHA-256 hashes; email tokens are atomic and single use; refused tokens get `token_invalid`, `token_expired` or `token_used`, never a code that reveals the account's state.
- Access tokens carry `iss`, `aud` and the `typ` header `at+jwt`, all required and compared exactly, and no personal data.
- The refresh cookie is `__Secure-refresh_token`, `Secure`, `HttpOnly`, `SameSite=Strict`, with a `Max-Age`, outside `dev` and `unittest`.
- A forced password change restricts every route with `CurrentUser` until the password changes.
- Optional MFA: TOTP with single-use recovery codes, a sign-in challenge without a session, codes counted towards the account lock, replay refused per time step, secrets AES-256-GCM encrypted, and the `amr` claim in every access token ([MFA](#mfa)).
- `EmailStr`-based email validation that rejects whitespace and control characters; `User-Agent` truncated to 512 and `X-Device-*` headers to 255 characters.
- Error logs carry `error_type` and, for database errors, `db_error_type`, `sqlstate` and `constraint`, never the exception text (`log_unexpected_error` in `src/app/core/errors.py`). SQLAlchemy runs with `hide_parameters`; the database password is masked in logs.
- Security headers on every response, the 500 included: `Content-Security-Policy: frame-ancestors 'none'`, plus `default-src 'none'` and `Cache-Control: no-store` under `API_PREFIX`; a validated request id; the client IP only from the ASGI scope, with proxy headers trusted only from `FORWARDED_ALLOW_IPS`.
- CORS origins from `CORS_ORIGINS`; `*` is refused because credentials are allowed. Methods and request headers are a fixed list in `src/app/main.py` (`CORS_METHODS`, `CORS_HEADERS`).
- Login CSRF protection on the routes that set or clear the refresh cookie ([Cross-site requests](#cross-site-requests)).
- A separate admin session: its own token audience, cookie and 8-hour end, sign-in only with a platform role and a second factor, and a step-up for `sensitive` permissions ([Admin session](#admin-session), [Step-up](#step-up)).
- A startup guard outside `dev` and `unittest` ([README → Configuration](../README.md#configuration)).
- OpenAPI docs are off in `prod`. The container runs as a non-root user.

Not yet implemented (see the [Roadmap](roadmap.md)):

- A request timeout and a coarse per-address limit at the proxy (deploy round).
- HSTS (owned by the TLS-terminating proxy).
- Authentication on `/metrics`.
- Hashing or dropping client IPs in logs (IPs are still logged).
- Dependency and image scanning in CI, an SBOM, signed images.
