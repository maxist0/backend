---
status: accepted, amended 2026-12-19 (idle timeout)
date: 2026-12-19
decision-makers: project owner
---

# Admin plane: a separate admin session with its own audience, cookie and step-up

Roadmap M2.6 (admin session) and M1.3 (step-up primitive); the design of the admin plane is in [roadmap.md → 1.5](../roadmap.md#15-admin-control-plane). The number was reserved for the admin plane; the manifest shape (`GET /api/v1/admin/manifest`) is not decided here and will amend this record.

## Context and Problem Statement

Every module's admin router is mounted under `<API_PREFIX>/admin/<module>` behind the core dependency `admin_access`, which answered 404 to everything (ADR 0020, ADR 0022). The admin frontend used the public access token. The platform permissions need `mfa` in `amr` ([ADR 0031](0031-second-factor-totp-and-login-challenge.md)), but nothing kept a public token away from the admin API, and `sensitive` permissions had no recent-factor check.

How does an admin sign in, how is the admin API kept apart from the public one, and how does a sensitive action prove a recent second factor, before the admin host (Track I) exists?

## Decision Drivers

* A token or cookie of the public sign-in never works on the admin API, and the reverse.
* Platform staff sign in with a password and a second factor every time.
* An admin session is short and has an absolute end.
* A sensitive action (a role grant, later impersonation and the user actions) needs a second factor of the last minutes.
* Module authors keep writing admin routes as before; the core gets no module code.
* It works in the path mode used now (`/admin` on the public host) and on the later admin host without a code change.

## Considered Options

* Admin tokens: the public token plus a role check; a second audience on the same key; a second signing key.
* Step-up: a 403 problem with a code; the RFC 9470 challenge (401 with `WWW-Authenticate: Bearer error="insufficient_user_authentication"`); a separate short-lived step-up token.
* Sign-in routes: in the public `auth` router under `/auth/admin/*`; a second router of the module under the admin prefix without the guard.

## Decision Outcome

Chosen by the owner on 2026-12-19:

* **Own audience, same key.** An admin access token has `aud = <JWT_AUDIENCE>-admin` (`Settings.admin_audience`, derived, so no deployment can give both APIs the same value). `decode_token(token, *, audience)` checks one audience exactly (RFC 8725 section 3.9, RFC 9068 section 4). `admin_access` checks the bearer token's signature, expiry and admin audience and answers 401 otherwise: the first line, without a database query. `AdminUser` (module `users`) adds the account checks of `CurrentUser` and requires `mfa` in `amr`; `require_platform_permission` reads the admin token.
* **`auth_time` in every access token** (OpenID Connect Core 1.0 section 2): the session's last proof of authentication, the sign-in or the latest step-up. It is stored in `sessions.auth_time` and copied on every rotation, like `amr`.
* **Sessions and challenges carry their audience** (`sessions.audience`, `login_challenges.audience`, `user` or `admin`). Every query of a refresh, a logout and an MFA step filters on it, so a value of the other sign-in is unknown there and cannot even trigger reuse detection. Revocations (logout-all, password change and reset, lock, deactivation, MFA removal) stay audience-agnostic and end admin sessions too.
* **The admin sign-in.** `POST /admin/auth/login` checks the password like the public login, then requires a platform role held now and a confirmed second factor. Without them the answer is the 401 of a wrong password, without a counted failure; the reason goes into the audit event `auth.admin_login_failed`. It always answers with an MFA challenge of the audience `admin`; `POST /admin/auth/login/mfa` re-checks the role under the user lock and opens the session. The family ends `ADMIN_SESSION_MAX_HOURS` (8) after the sign-in, whatever the refreshes.
* **Its own cookie.** `admin_refresh_token` (`__Secure-admin_refresh_token` outside `dev` and `unittest`), `HttpOnly`, `SameSite=Strict`, host-only, `Path=<API_PREFIX>/admin/auth`. The public cookie keeps `Path=<API_PREFIX>/auth`, so a browser sends neither to the other's routes. A refresh refuses and revokes an admin session whose user no longer holds a platform role.
* **Step-up as a 403 problem.** A route that checks a `sensitive` permission answers 403 `step_up_required` when `auth_time` is older than `STEP_UP_MAX_AGE_MINUTES` (5). The order is `permission_denied`, `mfa_required`, `step_up_required`, so a caller without the permission learns nothing. `POST /admin/auth/step-up` takes a TOTP or recovery code, sets the live session row's `auth_time` and returns a new access token of the same session; the refresh token stays. A wrong code is 400 `wrong_mfa_code`, never 401, and counts towards the account lock.
* **`AdminContribution.sign_in_router`.** A module's second admin router, mounted under the same prefix without `admin_access` and outside the OpenAPI document; only `auth` has one (login, MFA step, refresh, logout). Admin routes use `AdminIdempotent` (the idempotency scope reads the admin token) and `by_admin_user`.
* **Path mode first.** Until the admin host exists the admin API lives under `/api/v1/admin/*` on the public host. The audience, the cookie path and the 401 of `admin_access` hold in both modes; the admin host adds the network separation (Traefik routes `/api/v1/admin` only there) and narrows the cookie to that host.

### Consequences

* Good, because a stolen public token, cookie or challenge opens nothing in the admin, and the 401 of `admin_access` costs no database query.
* Good, because a module's admin routes need no change beyond `AdminUser`, `AdminIdempotent` and `by_admin_user`.
* Good, because the step-up reuses the MFA check, its counters and its audit events, and a client can retry the refused request with the same `Idempotency-Key` (the refusal comes before the idempotency guard).
* Bad, because one key signs both audiences: a leaked `JWT_SECRET_KEY` forges both. A second key would add a secret, a startup-guard entry and a rotation for no gain against that leak.
* Bad, because the admin session has no idle timeout yet: an unused session lives until its 8-hour end. The access token lasts `ACCESS_TOKEN_EXPIRE_MINUTES`; the refresh cookie is the only thing that outlives it.
* Bad, because while the admin runs in path mode, the public SPA's origin can call the admin API with an admin token; the admin host removes this.
* Neutral, because the sqladmin panel keeps its shared login, and its actions audit the actor type `admin` without a person until ForwardAuth replaces it (README known issue 47).

## Pros and Cons of the Options

### The public token plus a role check

* Good, because there is nothing new to build.
* Bad, because every XSS on the public site would carry a token that the admin API accepts, and the admin session could not have its own lifetime.

### A second signing key

* Good, because a leaked public key alone does not forge admin tokens.
* Bad, because a second secret with its guard and rotation buys nothing while both keys live in the same process and the same secret store.

### RFC 9470 step-up challenge

* Good, because it is the standard for OAuth resource servers.
* Bad, because its 401 makes every client refresh and replay the request, which sends nothing new; the error and its `max_age` belong in `WWW-Authenticate`, which the problem-details clients do not read. Our API is its own authorization server, so the 403 problem with a stable code (ADR 0002) says the same with less machinery.

### A separate step-up token

* Good, because the access token would stay unchanged.
* Bad, because the client would hold two tokens and every sensitive route would read a second header.

### Sign-in routes under `/auth/admin/*`

* Good, because no contract field is needed.
* Bad, because the admin host would have to route part of the public `/auth` tree, and the admin cookie's path would overlap the public one's.

## Amendment 2026-12-19: idle timeout

Owner decision after the first review of the slice: an admin session also ends after `ADMIN_SESSION_IDLE_MINUTES` (10) without activity, which closes the "no idle timeout" consequence above.

* Activity is the issuance of a token: the sign-in and every refresh write a session row (`created_at`), and a step-up renews the live row's `auth_time`. `POST /admin/auth/refresh` revokes the family as `admin_idle_timeout` (audit `auth.session_revoked`, actor `system`) and answers 401 `invalid_refresh_token` with the cookie cleared when `greatest(created_at, auth_time)` of the presented live row lies more than the idle timeout back (database clock). No new column: the step-up counts through `auth_time`.
* Admin access tokens live `ADMIN_ACCESS_TOKEN_EXPIRE_MINUTES` (5), which a validator keeps below the idle timeout: an active admin refreshes inside the window, and an idle admin's token runs out before it.
* The cookie's `Max-Age` stays at the family end, not the idle window: a step-up renews the activity without rewriting the cookie, so a shorter cookie would end an active session. The server-side check is the control; the browser cannot extend it.
* Considered: a `last_active_at` column (a migration for what `created_at` and `auth_time` already say), and the refresh token's `expires_at` set to the idle window (the step-up would then have to rotate the refresh token, which it never sees in its response).

## More Information

* [authentication.md → Admin session](../authentication.md#admin-session) and [→ Step-up](../authentication.md#step-up) describe the flows, the lock order and the answers.
* [permissions.md → Checking](../permissions.md#checking) describes the order of the refusals.
* Revision `f443be92b8a4` adds the columns ([database.md](../database.md#migrations)).
* RFC 9470 (OAuth 2.0 Step Up Authentication Challenge Protocol, September 2023; checked 2026-12-19); the OWASP Session Management Cheat Sheet (absolute timeout of 4 to 8 hours for a working day, NIST SP 800-63B bounds; checked 2026-12-19).
