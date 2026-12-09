---
status: accepted
date: 2026-12-07
decision-makers: project owner
---

# A short reuse interval for the previous refresh token

## Context and Problem Statement

Refresh tokens rotate on every use, and a rotated token presented again revokes its whole session family. RFC 9700 section 4.14.2 recommends this for public clients: if a token is stolen and both the thief and the client use it, one of them presents an invalidated token, and the server revokes the active one.

A legitimate client presents the previous token too, when the server rotated but the answer never arrived: the mobile network drops, the device sleeps, the tab closes, a proxy times out. The browser never stores the new cookie, the frontend treats the failure as transient and keeps the session, and its next refresh sends the old cookie. The server revokes the family, and the user is signed out on every device (frontend backend-contract.md, task 5). Two tabs refreshing at once is solved on the frontend (Web Lock); a lost answer cannot be.

## Decision Drivers

* A lost refresh answer must not sign the user out everywhere.
* Theft detection must stay for every other case, and a tolerated reuse must leave a trace.
* The atomic refresh gate, the user lock and the lock order stay as they are; no Redis state.
* A rotated token must still never be refused with 429 by the family's rate limit, which a thief could keep full ([ADR 0013](0013-rate-limiting-in-the-app-on-redis.md)).

## Considered Options

* A reuse interval: the most recently rotated token, once, within a few seconds of its rotation.
* The same, but any number of uses within the interval (Auth0's "rotation overlap period").
* No interval: keep strict reuse detection.

## Decision Outcome

Chosen option: "a reuse interval, once", because it covers the lost answer and keeps detection for everything else, with one conditional `UPDATE` and no change to the rate limit.

* Setting `REFRESH_TOKEN_REUSE_INTERVAL_SECONDS`, default 15, bounds 0 to 60; 0 switches it off. 15 s covers the frontend's own retries after a transient failure (about 1 to 10 s); a minute at most, because a stolen previous token is usable for that long.
* `sessions.replaced_by_id` points from a replaced session to the one that replaced it. The rotation writes it, with the successor's id generated in Python before the `UPDATE`. A plain uuid without a foreign key: it is only followed by primary key, and the cleanup deletes a family's rows together.
* When the rotation gate refuses a token whose reason is `rotated`, one conditional `UPDATE ... RETURNING` under the user lock decides: it revokes the token's successor as `superseded` only if the successor is still live (nobody used it) and the rotation lies within the interval on the database clock, like the gate. The gates and the window use `statement_timestamp()`, not `now()`: a refresh can wait on the user lock long after its transaction began, and the window is judged when the decision runs. On a hit the client gets a new pair in the same family, and the superseded row points at the new session.
* Once only: after a tolerated use the successor is no longer live, so the same token again is reuse. Presenting the superseded successor is reuse as well, so whoever got it (only a thief who refreshed with the stolen token first) revokes the family with it. An older token's successor has been used, so it is never tolerated; neither is any token after the interval, nor a token whose family was revoked (logout, logout-all, password change).
* Reuse means a token revoked as `rotated` or `superseded`, on refresh and on logout. Logout with the previous token stays reuse, also inside the interval.
* Every tolerated use writes the audit event `refresh_reuse_tolerated`, increments `auth_refresh_token_reuse_tolerated_total` and logs `auth.refresh_reuse_tolerated` with the user and family ids.
* Rate limit: unchanged. The per-family limit counts only live tokens, so a rotated token always reaches the decision. A tolerated use is not counted; it happens at most once per rotation, and every rotation is counted.

### Consequences

* Good, because a lost refresh answer no longer ends every session of the user.
* Good, because the superseded successor is a trap: whoever presents it revokes the family. Detection still needs the legitimate client to refresh again: a thief who presents the stolen previous token first holds the family alone until the real client's next refresh, and if that client never refreshes again (the tab was closed), nothing detects the theft before the family ends.
* Good, because the decision is one statement under the user lock, on the gate's clock.
* Bad, because for up to the interval a thief who holds the previous token is not detected at once: whoever presents it first gets the pair (RFC 9700 section 4.14.2 assumes no such window). The other party's next refresh revokes the family.
* Bad, because two lost answers in a row within the interval still sign the user out: the second retry is reuse.
* Bad, because a password change keeps the caller's family: a stolen previous token of that family is still tolerated once within the interval after the change, like before it. A password reset and logout-all revoke every family, so they end it.
* Neutral, because two parallel refreshes with the same live token now both succeed: the second is a tolerated reuse, and the first pair is superseded. A client that kept the first pair would trip reuse detection with it. The frontend serialises refreshes per browser with the Web Locks API, so one browser never sends the same refresh token twice in parallel and keeps only one pair.
* Neutral, because `sessions` grows by one nullable column, and the audit log's CHECK constraint by one value.

## Pros and Cons of the Options

### Any number of uses within the interval

* Good, because repeated lost answers within the interval keep the session.
* Bad, because each use issues tokens that the family's rate limit does not count, unless rotated tokens are counted before the lock, which a thief could use to hide a replay.
* Bad, because a thief and the client can hand the pair back and forth for the whole interval without either being detected.

### No interval

* Good, because detection is immediate in every case.
* Bad, because a lost refresh answer signs the user out on every device.

## More Information

Code: `refresh_session`, `_tolerate_reuse` in `src/app/modules/auth/service/sessions.py`; `rotate_session`, `supersede_successor` in `src/app/modules/auth/crud/sessions.py`; migration `9aa625ed85af`. Sources: RFC 9700 section 4.14.2 (checked 2026-12-07); Auth0, "Configure Refresh Token Rotation" (rotation overlap period, checked 2026-12-07).
