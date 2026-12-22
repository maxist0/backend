# API structure

The routes of the API, the error format and the response conventions. The API contract is owned by the backend; the frontend's view of it is [backend-contract.md](../../frontend/documentation/backend-contract.md). The rules for writing routes are in [AGENTS.md](../AGENTS.md) (Architecture rules, Errors and responses). To add a resource, see [modules.md](modules.md).

Form: reference. The live document is `GET /openapi.json` (off in `prod`); `tests/unit/core/openapi_snapshot.json` is the committed copy.

## Conventions

| Topic | Rule |
|---|---|
| Version | Module routers are mounted under `API_PREFIX` (default `/api/v1`). `/`, `/health`, `/health/startup`, `/health/ready` and `/metrics` stay unprefixed. |
| Success | A typed Pydantic model, no envelope. A 202 or 204 has no body and no `Content-Type`. |
| Errors | RFC 9457 `application/problem+json` ([ADR 0002](adr/0002-rfc9457-errors-plain-responses-api-v1.md)). |
| Paths | Plural nouns, kebab-case; actions as sub-resources (`/auth/password/reset`). |
| IDs, times | IDs are UUID strings. Timestamps are RFC 3339 in UTC. |
| Lists | A page at a time, newest first: query `limit` (default 20, 1 to 100) and `cursor`; the answer is `{"items": [...], "next_cursor": "..."}`, and `next_cursor` is `null` on the last page. Pass it unchanged as `cursor` for the next page; it is opaque. An unknown or malformed cursor is a 422 `validation_error` at `query.cursor`. No total count, no backward paging. Rows created after the first page do not appear on later pages ([ADR 0017](adr/0017-cursor-pagination.md)). No built-in route lists anything yet. |
| Auth | `Authorization: Bearer <access token>`. The refresh token travels only in the cookie `__Secure-refresh_token` (`refresh_token` in `dev` and `unittest`): `Secure` outside them, `HttpOnly`, `SameSite=Strict`, path `<API_PREFIX>/auth`, `Max-Age` the token's remaining life ([authentication.md](authentication.md#the-refresh-cookie)). A forced password change makes every route with `CurrentUser` answer 403 `password_change_required` until the password changes ([authentication.md](authentication.md#forced-password-change)). |
| Request id | Every response has `X-Request-ID`; a valid client value is echoed. |
| Request bodies | Pydantic models with `extra="forbid"`: an unknown field is a 422. At most `MAX_REQUEST_BODY_BYTES` (1 MiB by default), else 413. |
| Rate limits | Per policy, 429 `rate_limited` with `Retry-After` ([Limits](#limits)). |
| Retries | Routes that create something or have a side effect accept an optional `Idempotency-Key`; a retry with the same key gets the stored response ([Idempotency keys](#idempotency-keys)). |

## Error format

```json
{
  "type": "about:blank",
  "title": "Unprocessable Content",
  "status": 422,
  "detail": "The request contains invalid input.",
  "code": "validation_error",
  "request_id": "0161c42e-d89a-4892-af69-4e8934eb2fd9",
  "errors": [{ "field": "username", "code": "string_too_short", "message": "String should have at least 3 characters" }]
}
```

- `code` is stable and machine-readable; clients branch on it, not on `detail`.
- `errors[]` appears only on a 422. A body field has no prefix; other sources are prefixed (`query.limit`, `header.x`, `cookie.x`, `path.note_id`).
- Every 401 carries `WWW-Authenticate: Bearer`.
- A 500 carries a generic `detail`, a `request_id` and never the exception text.
- A 429 `rate_limited` carries `Retry-After` in whole seconds: after that wait the same request is accepted again ([Limits](#limits)).
- A route marked idempotent can also answer 400 `idempotency_key_invalid`, 409 `idempotency_key_in_use` (with `Retry-After: 1`), 409 `idempotency_outcome_unknown` and 422 `idempotency_key_reused` ([Idempotency keys](#idempotency-keys)); its OpenAPI operation lists them.
- Statuses that the framework raises get the reason phrase in snake case as `code`: 404 `not_found` for an unknown path, 405 `method_not_allowed`, 413 `content_too_large` for a body above `MAX_REQUEST_BODY_BYTES`.
- Services raise `AppError` subclasses (`BadRequest`, `Unauthorized`, `Forbidden`, `NotFound`, `Conflict`, `RateLimitedError` in `src/app/core/errors.py`); a module sets its own `code` in its `errors.py`. The codes of the auth module are in `src/app/modules/auth/errors.py`, the users module's `password_change_required` (403) in `src/app/modules/users/errors.py`; the list with the meaning for clients is in [backend-contract.md](../../frontend/documentation/backend-contract.md#error-codes).
- The email-token routes (`POST /auth/password/reset`, `POST /auth/email/verify`) answer a refused token with 400 `token_used` (redeemed), `token_expired`, or `token_invalid` for every other reason, so the code tells nothing about the account ([authentication.md](authentication.md#pending-email-tokens), Token errors).
- `PUT /users/me/password` and `POST /auth/password/reset` answer a new password equal to the current one with 400 `password_unchanged`; nothing changes, and a reset link stays valid.

Status codes: 200 read or update, 201 create, 202 accepted for later work, 204 no content, 400 bad input, 401 missing or invalid credentials, 403 authenticated but not allowed, 404 not found, 409 conflict, 413 body too large, 422 validation, 429 rate limited, 500 unexpected.

## Core routes

| Method | Path | Purpose |
|---|---|---|
| GET | `/` | Entry points of the API (`docs_url`, `metrics_url`, `auth_url`) |
| GET | `/health` | Liveness: answers while the process serves requests, checks no dependency |
| GET | `/health/startup` | Startup: 503 while a migration of this image is missing; 200 at the head or ahead of it (a newer image migrated the database) |
| GET | `/health/ready` | Readiness: PostgreSQL `SELECT 1` and Redis `PING`; 503 with the failed check, never error text |
| GET | `/metrics` | Prometheus exposition (plain text); not in the OpenAPI document; mounted only with `METRICS_ENABLED` |

## Module routes

All paths below are relative to `API_PREFIX`. "Bearer" means an access token is required.

**users** (tag `users`)

| Method | Path | Status | Auth | Purpose |
|---|---|---|---|---|
| GET | `/users/me` | 200 | Bearer | Profile of the signed-in user |
| PATCH | `/users/me` | 200 | Bearer | Update the profile (`display_name`); at most 30 per minute; key |
| PUT | `/users/me/password` | 204 | Bearer | Change the password; needs the current password; signs out the other sessions; key |
| PUT | `/users/me/email` | 202 | Bearer | Request an email change; needs the current password; a link goes to the new address; key |
| GET | `/users/me/mfa` | 200 | Bearer | The confirmed MFA methods, the unused recovery codes, the methods that can still be set up |
| POST | `/users/me/mfa/totp` | 201 | Bearer | Start an authenticator setup; needs the current password; returns the secret and the `otpauth://` URI |
| POST | `/users/me/mfa/totp/confirm` | 200 | Bearer | Turn the authenticator on with one of its codes; signs out the other sessions; returns the recovery codes |
| DELETE | `/users/me/mfa/totp` | 204 | Bearer | Remove the authenticator app; needs the current password and a code (JSON body) |
| POST | `/users/me/mfa/recovery-codes` | 200 | Bearer | Replace the recovery codes; needs the current password and a code |
| GET | `/users/me/sessions` | 200 | Bearer | The live sessions (one per login), newest login first, paged; `current` marks the calling one ([authentication.md](authentication.md#managing-sessions)) |
| DELETE | `/users/me/sessions/{session_id}` | 204 | Bearer | End one session; no password needed; 404 `session_not_found` for another user's, an unknown or an ended one |

Every route under `/users/me` is in the module `users`, every route under `/auth` in the module `auth` ([ADR 0032](adr/0032-code-follows-the-url-split.md)).

**auth** (tag `authentication`)

| Method | Path | Status | Auth | Purpose |
|---|---|---|---|---|
| POST | `/auth/register` | 201 | none | Create an account and mail a verification link; key |
| POST | `/auth/login` | 200 | none | OAuth2 password form; returns an access token and the user and sets the refresh cookie, or, for an account with MFA, a challenge (`mfa_required: true`) |
| POST | `/auth/login/mfa` | 200 | challenge in body | Finish a sign-in with the challenge and a TOTP or recovery code; returns what `/auth/login` returns and sets the refresh cookie |
| POST | `/auth/refresh` | 200 | refresh cookie | Rotate the refresh token, return a new access token |
| POST | `/auth/logout` | 204 | refresh cookie | End this session, clear the cookie |
| POST | `/auth/logout-all` | 204 | Bearer | End every session of the user |
| POST | `/auth/password/forgot` | 202 | none | Mail a reset link; the answer is the same for every address; key |
| POST | `/auth/password/reset` | 204 | token in body | Set a new password; signs out every session; key |
| POST | `/auth/email/verify` | 204 | token in body | Redeem a verification or email-change token; key |
| POST | `/auth/email/verify/resend` | 202 | Bearer | Mail a new verification link; key |

"key": the route accepts `Idempotency-Key` ([Idempotency keys](#idempotency-keys)). Login, refresh, the logouts, ending a session and the MFA routes do not: a response with a token, a cookie, a secret or recovery codes is never stored, a spent code must not be replayed, and the logouts and `DELETE /users/me/sessions/{session_id}` are idempotent by nature.

The flows behind these routes are described in [authentication.md](authentication.md).

**Configuration** (module `config`)

| Method | Path | Status | Auth | Purpose |
|---|---|---|---|---|
| GET | `/config` | 200 | none | The API version and the public flags and settings for the frontend; the same answer for every caller; 120 per minute per address ([runtime-config.md](runtime-config.md#the-public-configuration)) |

**Admin API** (outside the OpenAPI document, [ADR 0021](adr/0021-admin-session-audience-and-step-up.md)). Every module's admin routes are under `/admin/<module>`; "Admin bearer" means an admin access token (audience `<JWT_AUDIENCE>-admin`), which `admin_access` checks before the route (401 otherwise, also for a public token). The admin sign-in answers with the shapes of the public one (`MfaChallengeResponse`, `LoginResponse`, `TokenResponse`).

| Method | Path | Status | Auth | Purpose |
|---|---|---|---|---|
| POST | `/admin/auth/login` | 200 | none | OAuth2 password form; always a challenge (`mfa_required: true`); 401 `invalid_credentials` also without a platform role or a second factor |
| POST | `/admin/auth/login/mfa` | 200 | challenge in body | Finish the admin sign-in; returns an admin access token and the user, sets the cookie `admin_refresh_token` (`Path=<API_PREFIX>/admin/auth`) |
| POST | `/admin/auth/refresh` | 200 | admin refresh cookie | Rotate the admin refresh token; keeps `auth_time`; refused when no platform role is left |
| POST | `/admin/auth/logout` | 204 | admin refresh cookie | End the admin session, clear its cookie |
| POST | `/admin/auth/step-up` | 200 | Admin bearer | `{method, code}`: renew `auth_time`; returns a new admin access token; 400 `wrong_mfa_code` for a wrong code |
| GET | `/admin/users/me` | 200 | Admin bearer | The admin's own account (`UserResponse`) |
| GET | `/admin/users` | 200 | Admin bearer, `users:user.read` | Accounts, paged, newest first unless `sort` says otherwise; `q`, `status` (repeatable), `mfa`, `platform_role`, `role` (repeatable), `created_from`, `created_to`, `last_login_from`, `last_login_to`, `never_logged_in`, `sort`; answers `CountedPage` with `total` ([authentication.md](authentication.md#admin-user-management)) |
| GET | `/admin/users/{user_id}` | 200 | Admin bearer, `users:user.read` | One account with `manage_block` |
| GET | `/admin/users/{user_id}/sessions` | 200 | Admin bearer, `users:user.read` | Live sessions of both audiences, paged |
| POST | `/admin/users/{user_id}/lock`, `/unlock`, `/deactivate`, `/reactivate`, `/force-password-change`, `/verify-email` | 200 | Admin bearer, `users:user.manage` (step-up) | The action; answers with the account; key |
| POST | `/admin/users/{user_id}/password-reset` | 202 | Admin bearer, `users:user.manage` (step-up) | Mail a reset link; 409 `account_unavailable` for a deactivated or admin-locked account (a timed lock does not refuse); key |
| DELETE | `/admin/users/{user_id}/mfa`, `/sessions`, `/sessions/{session_id}` | 204 | Admin bearer, `users:user.manage` (step-up) | Remove MFA, end all sessions, end one; key |
| GET | `/admin/manifest` | 200 | Admin bearer | The modules that are on, the sidebar entries the caller's permissions allow and, with `admin:tool.read`, the external tools ([permissions.md](permissions.md#the-admin-module)) |
| GET, POST | `/admin/permissions/...` | | Admin bearer | Platform roles, one assignment by id ([permissions.md](permissions.md#the-admin-api)) |
| GET | `/admin/organizations`, `/admin/organizations/{org_id}` | 200 | Admin bearer, `organizations:organization.read` | Every organization with a name search (`q`), `sort`, `CountedPage`; one by id ([organizations.md](organizations.md#the-admin-lookup)) |
| GET, POST | `/admin/audit/...` | | Admin bearer, `audit:event.read` | The audit search (with `sealed`), one event, its client data (`audit:pii.read`, step-up; each read is audited), the event types, the chain status and days, a verification on demand (`audit:chain.verify`) ([audit.md](audit.md#the-admin-api)) |
| GET, PUT, POST | `/admin/config/...` | | Admin bearer, `config:runtime.read`; changes `config:runtime.manage` (step-up) | Modules with kill switches and log levels, flags with overrides, runtime settings with their source; every change takes a reason ([runtime-config.md](runtime-config.md#the-admin-api)) |

A route that checks a `sensitive` permission answers 403 `step_up_required` without a second factor of the last `STEP_UP_MAX_AGE_MINUTES`; after `POST /admin/auth/step-up` the client repeats it with the new token and the same `Idempotency-Key`.

## Limits

**Request body.** A body larger than `MAX_REQUEST_BODY_BYTES` (default 1 MiB) is refused with 413 `content_too_large`: at once when `Content-Length` declares it, otherwise (a chunked body) as soon as the bytes read pass the limit. The request middleware enforces it for every route ([ADR 0013](adr/0013-rate-limiting-in-the-app-on-redis.md)). Routes do not list the 413 in their OpenAPI `responses`, like the 500.

**Rate limits.** Each limit is a policy with a key and a sliding window. A request above the limit gets 429 `rate_limited` with `Retry-After` (seconds until the window is free again), and nothing else happens: no lookup, no password check, no mail, no rotation. Refused requests count too, so a client that keeps sending stays refused until it waits `Retry-After`. Routes with a limit list the 429 in their `responses`. While Redis fails the limits are off (known issue 31).

| Route | Key | Limit |
|---|---|---|
| `POST /auth/login` | client address (IPv6 per /64) | 20 per minute |
| `POST /auth/login` | IPv6 /48 network (IPv4 clients are not counted) | 100 per minute |
| `POST /auth/login` | client address and username (any casing) | 10 per 15 minutes |
| `POST /auth/login/mfa` | client address | 20 per minute; each challenge also takes at most `auth.login_challenge_max_attempts` codes |
| `POST /auth/register` | client address | 5 per hour |
| `POST /auth/password/forgot` | client address (IPv6 per /64) | 5 per 15 minutes |
| `POST /auth/password/forgot` | IPv6 /48 network (IPv4 clients are not counted) | 25 per 15 minutes |
| `POST /auth/password/forgot` | email address (any casing, from any client) | 3 per hour |
| `POST /auth/password/reset` | client address | 10 per 15 minutes |
| `POST /auth/email/verify` | client address | 10 per 15 minutes |
| `POST /auth/email/verify/resend` | user | 3 per hour |
| `POST /auth/email/verify/resend` | the address the mail goes to | 3 per hour |
| `POST /auth/refresh` | client address | 60 per minute |
| `POST /auth/refresh` | login session (refresh-token family); only a live refresh token is counted | 10 per minute |
| `PUT /users/me/password` | user | 5 per 15 minutes |
| `PUT /users/me/email` | user | 5 per 15 minutes |
| `PUT /users/me/email` | the requested new address, from all accounts (after the password check, before the address is checked) | 3 per hour |
| `PATCH /users/me` | user | 30 per minute |
| `POST /users/me/mfa/totp` | user | 5 per 15 minutes |
| `POST /users/me/mfa/totp/confirm` | user | 10 per 15 minutes |
| `DELETE /users/me/mfa/totp` | user | 5 per 15 minutes |
| `POST /users/me/mfa/recovery-codes` | user | 5 per 15 minutes |
| `DELETE /users/me/sessions/{session_id}` | user | 30 per 15 minutes |
| `POST /admin/auth/login` | as `POST /auth/login`, in own policies (`auth.admin_login.*`) | 20 per minute, 100 per minute per /48, 10 per 15 minutes per address and login name |
| `POST /admin/auth/login/mfa` | client address | 20 per minute |
| `POST /admin/auth/refresh` | client address; login session | 60 per minute; 10 per minute |
| `POST /admin/auth/step-up` | admin | 10 per 15 minutes |
| every action under `/admin/users/{user_id}` | admin | 60 per minute (`users.admin_action.user`) |
| every read under `/admin/audit` | admin | 600 per minute (`audit.read.user`) |
| every read under `/admin/organizations` | admin | 300 per minute (`organizations.admin_read.user`) |
| `POST /admin/audit/verifications` | admin | 6 per minute (`audit.verify.user`) |

- The login and forgot-password limits count the submitted username or address whether or not an account has it, before any lookup, so a 429 tells nothing about accounts. The same holds for the new address of an email change.
- A 429 on refresh leaves the refresh cookie valid; refresh again after `Retry-After`. A refresh token that was already rotated is never refused with 429: it always reaches the reuse check, which revokes its family.
- The client address is the one uvicorn takes from the trusted proxy (`FORWARDED_ALLOW_IPS`; `*` and catch-all networks are refused outside `dev`/`unittest`). IPv6 clients are counted per /64 network, and on login and forgot-password also per /48.
- The limits run in front of the account lock (`users.login_max_attempts`), which is unchanged ([authentication.md](authentication.md#two-kinds-of-lock)).
- `Retry-After` and `X-Request-ID` are exposed to the allowed CORS origins (`Access-Control-Expose-Headers`).
- A replay of a stored response (see below) counts against the route's limits like any request; it does not reach the limits a service counts itself (per email or recipient). A 429 is never stored: after `Retry-After` the same request with the same key runs normally.

## Idempotency keys

A route marked "key" in the tables above accepts the header `Idempotency-Key` ([draft-ietf-httpapi-idempotency-key-header-09](https://datatracker.ietf.org/doc/html/draft-ietf-httpapi-idempotency-key-header-09), [ADR 0014](adr/0014-idempotency-keys-in-postgres-same-transaction.md)). It is optional: without it the request runs as before.

**The key.** One value per intended operation, kept across the retries of that operation, and a new one whenever the request changes (another body, another target). Format: 16 to 255 characters of `A-Z a-z 0-9 + / = _ . : ~ -`, bare (`Idempotency-Key: 019abcde-…`) or as the draft's quoted string (`Idempotency-Key: "019abcde-…"`); both are the same key. A UUID (v4 or v7) fits. Keys compare exactly. Keys belong to the signed-in user, or for a request without a valid access token to the route.

| Situation | Answer |
|---|---|
| First request with the key | Runs normally. Its response is stored when it is not a 5xx or a 429. |
| Same key, same request (method, path, query string, body) | The stored response: same status, body and `Content-Type`, plus `Idempotent-Replayed: true`. Nothing runs again. |
| Same key, another request | 422 `idempotency_key_reused`. |
| Same key while the first request is still running | 409 `idempotency_key_in_use` with `Retry-After: 1`; retry after the wait. A request that holds the key uncommitted makes the second one wait up to 0.5 s first. |
| Same key, the first request committed but its response was lost (a crash, a 5xx after the commit) | 409 `idempotency_outcome_unknown` once the key is 60 s old. The request is never run again: read the current state, and use a new key for a new attempt. |
| Header malformed, empty or sent twice | 400 `idempotency_key_invalid`; nothing runs. |

- Every marked route has a rate limit, counted before the key is written; a 429 leaves no key.
- A request that fails before it wrote anything (a validation error, a 409 `user_exists`, a 401) leaves no key: a retry runs again. A refusal after a write is stored and replayed, for example a wrong current password, whose failure counter was written.
- A replayed problem keeps the `request_id` of the original request in its body; the `X-Request-ID` header is the retry's own.
- A key is kept for `core.idempotency_retention_hours` (24) and deleted within the following hour (the OpenAPI text of the header states the configured value). After that the same key starts a new request.
- `POST /auth/password/forgot` commits at the same point for every address, so a parallel request with the same key gets the same answer (409 `idempotency_key_in_use`) whether the address is registered or not.
- `Idempotent-Replayed` is exposed to the allowed CORS origins.
- A replay of `PUT /users/me/password` needs a valid access token: the change ends the old one, so the client refreshes and then retries with the same key.

## OpenAPI texts

Every module route declares a `summary` (imperative, at most 60 characters), a `status_code`, a `response_model` or return annotation, and the error `responses` it can produce through `problem_responses(...)`, which lists the possible `code` values. The route docstring becomes the description in Swagger, so it is written for API consumers: what the route does, who may call it, side effects and errors. `tests/unit/core/test_openapi_contract.py` checks that every module path is under the prefix, that every module route declares problem-detail errors, that body-less responses have no content, and that the whole document equals the snapshot.

After an intended contract change, regenerate the snapshot and review the diff:

```bash
UPDATE_OPENAPI_SNAPSHOT=1 uv run pytest tests/unit/core/test_openapi_contract.py
```
