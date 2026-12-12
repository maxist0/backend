---
status: accepted
date: 2026-12-11
decision-makers: project owner
---

# MFA: TOTP with recovery codes, a login challenge, and a schema open for more methods

Roadmap item M1.0, pulled forward from M1.3: platform roles (M1.1, [ADR 0022](0022-permissions-platform-roles-and-declared-permissions.md)) need an active second factor and an access-token claim that shows it. It replaces the three 501 stubs `/auth/2fa/*` (known issue 40). Names and module placement follow [ADR 0032](0032-code-follows-the-url-split.md): the setup lives in `users` under `/users/me/mfa`, the login step in `auth` under `/auth/login/mfa`.

## Context and Problem Statement

Accounts sign in with a password only. ADR 0022 lets platform permissions count only in a session whose token proves a second factor, and requires a second factor on every account that holds a platform role. SMS and email codes are likely later. Only TOTP is built now, but they should not need a redesign.

How does an account prove a second factor at sign-in? Where does the proof live after the sign-in? How is the TOTP secret kept, which unlike a password cannot be hashed?

## Decision Drivers

* No session, and no refresh cookie, before the second factor.
* A known password must not buy unlimited code guesses.
* A code works once: a TOTP code once per step, a recovery code once.
* A database dump alone must not yield the TOTP secrets.
* The proof survives refresh rotation and needs no lookup per request.
* SMS and email can be added as new methods without changing the tables or the API shape.
* No new service; a dependency only where it saves real code.

## Considered Options

* Login flow: two steps with a stored challenge; two steps with a 401 problem that carries the challenge; one step with an `otp` form field.
* Secret at rest: AES-256-GCM under its own key; AES-256-GCM under a key derived from `JWT_SECRET_KEY`; plain text.
* TOTP: pyotp; about 25 lines of own code on `hmac`.

## Decision Outcome

Chosen by the owner on 2026-12-11:

* **Two steps with a challenge.**
  * `POST /auth/login` answers 200 with either the tokens or a challenge: `mfa_required: true`, `challenge_token`, `expires_in` and `methods`. The field `mfa_required` tells the two answers apart.
  * `POST /auth/login/mfa` takes the challenge with `method` and `code` and returns the tokens and the cookie.
  * The challenge is a row in `login_challenges` that stores only a SHA-256 hash. It lives `LOGIN_CHALLENGE_TTL_SECONDS` (300) and takes at most `LOGIN_CHALLENGE_MAX_ATTEMPTS` (5) codes. It works once and is tied to the credential version (`password_changed_at`).
  * One conditional `UPDATE` counts an attempt and is the challenge's gate.
  * The password step does not reset the failure counter. A wrong code counts like a wrong password, so `LOGIN_MAX_ATTEMPTS` locks the account and sends the lock notice.
* **The proof is the `amr` claim (RFC 8176)**, stored per session family in `sessions.amr` and copied on every rotation:
  * a password alone gives `["pwd"]`;
  * a password and a TOTP code give `["pwd", "otp", "mfa"]`;
  * a password and a recovery code give `["pwd", "mfa"]`.

  M1.1 checks `mfa`. The claim is required; a token without it is refused.
* **AES-256-GCM under `TOTP_ENCRYPTION_KEY`**, a new secret with a startup-guard entry.
  * The ciphertext's associated data is `<user_id>:<method_id>`, so a ciphertext copied onto another row does not decrypt.
  * The stored form `v1:<base64>` names the key version for a later rotation.
  * `cryptography` was already installed through `pyjwt[crypto]` and becomes a direct dependency.
* **pyotp** for the codes and the `otpauth://` URI, with a window of ±1 step. The step of the last accepted code is stored, and a conditional `UPDATE` refuses that step and every earlier one (RFC 6238 section 5.2).
* **A method-agnostic schema.**
  * `mfa_methods` holds one row per user and method: `method` as a value enum, with only `totp` so far. It has `secret_encrypted` for TOTP and `target` for a phone number or an address, which a method that sends codes will use.
  * The second step dispatches on `method`.
  * The API lists the methods a challenge accepts (`methods`) and the methods a user can still set up (`enrollable_methods`).
  * Ten recovery codes of 80 bits each are created with the first factor and stored as SHA-256 hashes.

### Consequences

* Good, because no token or cookie exists before the second factor, and a stolen challenge alone is worth five guesses at most.
* Good, because a request needs no extra lookup: `amr` travels in the token, and the session row keeps it across refreshes.
* Good, because SMS and email need a new enum value with its migration, a send step, and the dispatch. The tables and the answers stay as they are.
* Bad, because `POST /auth/login` has two answer shapes. A client must check `mfa_required` before it reads `access_token`.
* Bad, because a lost `TOTP_ENCRYPTION_KEY` makes every TOTP secret unreadable. The admin action "Remove MFA" and the recovery codes are the way out, and the key belongs in the backups of the secrets.
* Bad, because the challenge step reveals that the password was right. Every two-step sign-in reveals this, and the lock counter bounds what an attacker gains from it.
* Bad, because an expired lock starts a new series of code guesses. With the password, someone can try `LOGIN_MAX_ATTEMPTS` codes every `LOGIN_LOCKOUT_SECONDS` without end (known issue 43, planned for M1.3). On an account with a second factor, a correct password does not reset the counter; only a correct code does.
* Neutral, because `cryptography` and pyotp (2.12.5, MIT, no known advisory as of 2026-12-11) are now direct dependencies.

## Pros and Cons of the Options

### Two steps with a 401 problem that carries the challenge

* Good, because `LoginResponse` stays one model.
* Bad, because a correct password then answers with an error status. Clients and proxies count it as a failure, and the challenge hides in a problem document.

### One step with an `otp` form field

* Good, because there is one request.
* Bad, because the password travels twice, the OAuth2 password form gets a field outside the standard, and a client cannot know beforehand whether to ask for a code.

### A key derived from `JWT_SECRET_KEY`

* Good, because there is no new secret.
* Bad, because rotating the JWT key would destroy every enrolled authenticator.

### Plain-text secrets

* Bad, because a dump or a backup yields a working second factor for every account.

### Own TOTP code

* Good, because there is no dependency, and RFC 6238 is short.
* Bad, because the owner preferred the maintained library for a security primitive.

## More Information

* [authentication.md → MFA](../authentication.md#mfa) describes the flows, commit points and lock order.
* RFC 6238 (TOTP) and RFC 8176 (`amr` values).
* The OWASP Multifactor Authentication Cheat Sheet recommends notifying the user when a factor is added, removed or bypassed with a recovery code. The three notice mails follow it.
