---
status: accepted
date: 2026-12-08
decision-makers: project owner
---

# Cursor pagination in the core

## Context and Problem Statement

No route lists anything yet, but every app built on the boilerplate will, and the conventions asked for bounded lists with stable ordering. Without a shared helper each module would write its own paging, most likely with `offset`, which repeats or skips rows when rows are inserted or deleted between two requests and gets slower the deeper it pages.

## Decision Drivers

* A module lists its rows without a core edit and with a few lines.
* Pages stay stable under concurrent writes: no duplicates, no gaps.
* The caller's ownership filter applies on every page (OWASP API1).
* Errors follow the existing contract; no new error code.
* Minimal: no machinery for cases that do not exist yet.

## Considered Options

* Keyset pagination on one unique, immutable UUID column, with an opaque cursor.
* Keyset pagination on `(created_at, id)`.
* `limit` and `offset`.

## Decision Outcome

Chosen option: "keyset pagination on one UUID column", because UUIDv7 primary keys ([ADR 0012](0012-schema-conventions-uuidv7-value-enums-usernames.md)) are unique, immutable and ordered by creation time, so one column gives a stable total order, a single-part cursor and an index range scan.

* `app.core` offers three names: `Pagination` (a route dependency: query `limit`, default 20, 1 to 100, and `cursor`, at most 64 characters), `paginate(db, statement, *, key, page)` for crud, and `Page[T]` (`items`, `next_cursor`) as the response model.
* `paginate` runs `WHERE key < :after ORDER BY key DESC LIMIT limit + 1`, newest first; the extra row tells whether a next page exists. It replaces any ordering or limit of the statement.
* The cursor is the last row's key, base64url without padding (22 characters); only that canonical form is accepted. It is not signed: it only marks a position, and the crud statement's filters run on every page.
* A cursor that the API did not issue is a 422 `validation_error` at `query.cursor`, raised as a `RequestValidationError` in the dependency, so the existing handler renders it and never echoes the input.
* No total count, no backward paging, no sort options, and no built-in list route. Tests use a probe route over `users`.

### Consequences

* Good, because a module needs a statement with its filters, `key=Model.id` and an index on `(filter columns, id)`.
* Good, because rows inserted or deleted between pages, the cursor's own row included, cause no duplicates or gaps.
* Bad, because the order is fixed: newest first by key. A module that opted out to UUIDv4 keys pages stably, but not by age.
* Bad, because a client cannot jump to page n or count the rows; a list that needs this is a later core change.
* Neutral, because the cursor reveals the last row's id, which the page already shows.

## Pros and Cons of the Options

### Keyset on `(created_at, id)`

* Good, because it orders by the database's creation time, also for UUIDv4 keys.
* Bad, because the cursor has two parts and the index three columns, for an order UUIDv7 already gives.

### `limit` and `offset`

* Good, because it is simple and allows jumping to a page.
* Bad, because inserts and deletes between requests repeat or skip rows, and deep pages scan every skipped row.

## More Information

Code: `src/app/core/pagination.py`. How a module uses it: [module-features.md](../module-features.md#listing-with-pagination). Tests: `tests/unit/core/test_pagination.py`, `tests/integration/core/test_pagination.py`. Checked on 2026-12-08 against FastAPI 0.163.1 (a `RequestValidationError` raised in a dependency is rendered like FastAPI's own, with `loc` `("query", "cursor")`), Pydantic 2.14.3 (PEP 695 generic `Page[T]`, schema name `Page_<Item>_`) and SQLAlchemy 2.1.8 (`Select[M]`).
