---
status: accepted, amended 2026-12-19 (sorting and a total count)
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

## Amendment 2026-12-19: sorting and a total count

Owner decision for the admin user list (shared data table in the admin frontend): a list route may opt into a sort chosen by the client and a count of the matches. The default stays as decided above, and routes that do not opt in are unchanged, their OpenAPI included.

* **Opt-in, beside the existing names.** `sorted_pagination(*fields)` is the route dependency (query `limit`, `cursor`, `sort`), `paginate_sorted(db, statement, *, key, page, columns, count=False)` the crud helper, `CountedPage[T]` the response model (`items`, `next_cursor`, `total`). `Pagination`, `paginate` and `Page` keep their contract, so no existing schema changes: a `total: int | None` on `Page` would have changed every `Page_*` schema of the OpenAPI document.
* **`sort`** is up to three comma-separated keys `field:asc` or `field:desc`, each field once, from the route's allow-list. Anything else is a 422 `validation_error` at `query.sort`. Without `sort` the order is newest first, as before.
* **Still keyset, never `OFFSET`.** `ORDER BY` the sort keys, each `NULLS LAST` (in both directions: rows without a value come last, whatever the direction), then the key column descending as the unique tiebreaker. The predicate for the next page is an OR chain, one branch per key (the earlier keys equal, `IS NULL` for a NULL; this one beyond, or NULL). A row comparison is shorter, but it cannot express mixed directions or NULLs.
* **The cursor binds the sort.** It is base64url of `[sort, values, key]`: the canonical sort text, the last row's sort values (typed: text, integer, time with zone, or NULL) and its key. A cursor of another sort, or of none, is a 422 at `query.cursor` ("The cursor belongs to another sort"), as is any cursor the API did not issue; only the canonical encoding is accepted. It stays unsigned: the caller's filters run on every page, and a forged position reaches only rows the filters allow. A value of the wrong type for its column is a 422 too. The cursor may be up to 4,400 characters (three text keys of 255 four-byte characters), so a route sorts only by bounded columns.
* **Text sorts ignore case where the column is searched without case.** `SortColumn(column, case_insensitive=True)` sorts by `lower(column)`. For the admin list: `username` by `lower(username)`, which the unique index `uq_users_lower_username` serves; `email` as stored (in lower case, served by `uq_users_email`); `display_name` by `lower(display_name)`.
* **`total`** is a separate `SELECT count(*)` over the filtered statement, run on every page when the route asks for it.

Measured on PostgreSQL 18.7 with 200,000 users (`EXPLAIN (ANALYZE, BUFFERS)`, 2026-12-19): the default order and the sorts by `username` and `email` take an index scan (0.03 to 0.11 ms); the sorts by `created_at`, `last_login_at` and `display_name` a parallel sequential scan with a top-N sort (22 to 40 ms, also for a page deep in the list); the count 12 ms. An index on `(last_login_at DESC NULLS LAST, id DESC)` brought that sort to 0.1 ms for 7.9 MB, but `last_login_at` changes on every sign-in, and an index on it ends the HOT updates of the sign-in's `UPDATE users`. No index was added; the count and the search scan the table anyway (README known issue 48).

* Good, because a client sorts by several columns without `OFFSET`, and pages stay stable under writes.
* Good, because existing routes and their OpenAPI stay as they were.
* Bad, because the count and the unindexed sorts scan the table; fine for an admin list, not for a large public one without an index.
* Bad, because a cursor carries the last row's sort values, so it is longer and shows them; the page shows them too.

## Pros and Cons of the Options

### Keyset on `(created_at, id)`

* Good, because it orders by the database's creation time, also for UUIDv4 keys.
* Bad, because the cursor has two parts and the index three columns, for an order UUIDv7 already gives.

### `limit` and `offset`

* Good, because it is simple and allows jumping to a page.
* Bad, because inserts and deletes between requests repeat or skip rows, and deep pages scan every skipped row.

## More Information

Code: `src/app/core/pagination.py`. How a module uses it: [module-features.md](../module-features.md#listing-with-pagination). Tests: `tests/unit/core/test_pagination.py`, `tests/integration/core/test_pagination.py`. Checked on 2026-12-08 against FastAPI 0.163.1 (a `RequestValidationError` raised in a dependency is rendered like FastAPI's own, with `loc` `("query", "cursor")`), Pydantic 2.14.3 (PEP 695 generic `Page[T]`, schema name `Page_<Item>_`) and SQLAlchemy 2.1.8 (`Select[M]`).
