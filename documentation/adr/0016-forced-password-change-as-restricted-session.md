---
status: accepted
date: 2026-12-07
decision-makers: project owner
---

# A forced password change makes the account a restricted session

## Context and Problem Statement

The admin action "Force password change" set `password_credentials.must_change`, but nothing read it (known issue 16): login, refresh and access tokens ignored it, and a change or reset did not clear it.

The flag lives in the auth module, while every authenticated route resolves the user through `CurrentUser` in the users module, which never imports auth ([ADR 0008](0008-module-layout-and-users-auth-split.md)). App modules must get the restriction without code of their own and without a core edit.

## Decision Drivers

* Modules get the check for free through `CurrentUser`.
* The import direction `core ← users ← auth ← modules` stays.
* No extra query per authenticated request; the admin action takes effect at once, also for access tokens already issued.
* A replay of a stored idempotent answer must not bypass the restriction ([ADR 0014](0014-idempotency-keys-in-postgres-same-transaction.md): a replay skips everything after the marker).

## Considered Options

* Move the flag to `users.password_change_required` and check it in `CurrentUser`.
* A claim in the access token.
* Read `password_credentials` in `CurrentUser`.

## Decision Outcome

Chosen option: "move the flag to `users`", because `CurrentUser` already loads the user row, so the check costs nothing and works the moment the admin sets it. `users.password_changed_at` sits there for the same reason.

* Login succeeds and says so: `LoginResponse.password_change_required`, and `UserResponse.password_change_required` (it survives a reload, after which the client only refreshes and reads `GET /users/me`).
* `CurrentUser` answers 403 `password_change_required` (`PasswordChangeRequiredError`, exported by `app.modules.users`) after its 401 checks, so an outdated token is still a 401 first.
* Allowed while restricted: `GET /users/me`, `PUT /users/me/password` and `POST /auth/logout-all`, through `CurrentUserAllowPasswordChange`; refresh and logout need only the cookie; the token routes (reset, verify) need no user. App modules never need the permissive alias.
* `OptionalUser` returns None for a restricted account: it acts as anonymous and gets no user-specific data.
* Idempotency: the scope of `Idempotent` treats a restricted account as anonymous (route scope), so a replay never hands it an answer stored before the restriction, and its refused request commits nothing, so it keeps no key. `PUT /users/me/password` uses its own marker, `IdempotentAllowPasswordChange`, that keeps the user scope: a retry after a lost answer comes after the change cleared the flag and must find the key stored before. `by_user` resolves the strict `CurrentUser`, so a restricted account gets 403 before any count and before the idempotency guard, also on a route whose only use of the user is its rate-limit key; the password change counts with the internal `by_user_allow_password_change`.
* A password change or reset clears the flag in the statement that writes `password_changed_at`. Both refuse the current password as the new one (400 `password_unchanged`), so the restriction cannot be ended without a change. The admin action sets it only for an account with a password credential, under the user lock; sessions stay.
* The admin action does not invalidate a pending email-change token. That is acceptable: forcing a password change is not a revocation (the admin lock and deactivation are, and they invalidate every open token); the restricted session cannot request a new change; and the password change that ends the restriction invalidates every open email token anyway. An administrator who suspects a takeover locks the account.
* Migration `668c82d91fef` adds the column, copies `must_change` and drops it; the downgrade copies it back.

### Consequences

* Good, because every route with `CurrentUser`, in every module, is restricted with no code of its own.
* Good, because the check costs no query and takes effect at once.
* Bad, because routes that use `CurrentUser` should list `PasswordChangeRequiredError` in their OpenAPI `responses`; the contract test does not enforce it.
* Bad, because a module route with `OptionalUser` serves a restricted account as anonymous, which its author may not expect; modules.md says so.
* Neutral, because the 403 is a contract change the frontend handles: it sends the user to the password-change page.

## Pros and Cons of the Options

### A claim in the access token

* Good, because it needs no query either, and the refresh after a change drops it (the change outdates the caller's token).
* Bad, because the admin action reaches live sessions only after `ACCESS_TOKEN_EXPIRE_MINUTES`.
* Bad, because it changes the token format and `TokenData` in the core.

### Read `password_credentials` in `CurrentUser`

* Good, because the flag stays where the credential is.
* Bad, because it costs a query on every authenticated request, and the users module would read an auth table, against ADR 0008.

## More Information

Code: `src/app/modules/users/dependencies.py` (`get_current_user`, `CurrentUserAllowPasswordChange`, `idempotency_scope`, `IdempotentAllowPasswordChange`), `src/app/modules/users/errors.py`, `admin_force_password_change` in `src/app/modules/auth/service/admin_actions.py`. Closes known issue 16.
