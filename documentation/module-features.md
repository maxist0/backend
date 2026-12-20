# Module features

How to use the core's features in a module route: pagination, rate limits, safe retries and the rest of the module toolbox. For developers who build an app on this boilerplate. Form: how-to, one section per feature.

The sections extend the notes example of [Adding a module](modules.md): they show what a route, a crud function or a service of that module adds for each feature. Read the step-by-step guide first. The rules behind the features are in [AGENTS.md](../AGENTS.md): Architecture rules, Security rules and Caching and background jobs.

## Listing with pagination

A route that returns a list takes `page: Pagination`, its crud function runs `paginate(...)`, and it returns `Page[XResponse]`, all from `app.core` ([ADR 0017](adr/0017-cursor-pagination.md)). The notes example in [modules.md](modules.md) does exactly this:

```python
# crud.py
async def list_notes(
    db: AsyncSession, owner_id: uuid.UUID, page: Pagination
) -> tuple[list[Note], str | None]:
    """Return a page of the owner's notes, newest first, and the next cursor."""
    return await paginate(
        db, select(Note).where(Note.owner_id == owner_id), key=Note.id, page=page
    )


# router.py
@router.get(
    "",
    status_code=status.HTTP_200_OK,
    summary="List the current user's notes",
    responses=problem_responses(Unauthorized, PasswordChangeRequiredError, 422),
)
async def list_notes(
    db: DbSession, current_user: CurrentUser, page: Pagination
) -> Page[NoteResponse]:
    """Return a page of the signed-in user's notes, newest first.

    Pass `next_cursor` as `cursor` to get the next page; it is `null` on the
    last page.
    """
    notes, next_cursor = await service.list_notes(db, current_user, page)
    return Page[NoteResponse](
        items=[service.note_to_response(note) for note in notes],
        next_cursor=next_cursor,
    )
```

- **Query parameters:** `limit` (default 20, 1 to 100) and `cursor`, the `next_cursor` of the previous page. A cursor that this API did not issue is a 422 `validation_error` at `query.cursor`, a `limit` out of range one at `query.limit`. List `422` in `responses`.
- **Order:** newest first along `key`, one unique and immutable UUID column, normally the UUIDv7 primary key (`Model.id`). `paginate` replaces any ordering or limit of the statement. A table that opted out to UUIDv4 keys still pages stably, but not by age.
- **Filters:** put every filter, the caller's ownership above all, into the statement. It runs on every page, so a cursor cannot reach rows the caller may not see; the cursor is not signed.
- **Index:** one on the filter columns and the key together, here `(owner_id, id)`, so a page is one index range scan.

### Sorting and counting

A list whose client chooses the order, or needs the number of matches, opts in with three other names from `app.core` ([ADR 0017, amendment](adr/0017-cursor-pagination.md#amendment-2026-12-19-sorting-and-a-total-count)). `GET /admin/users` is the example (`src/app/modules/users/router/admin_users.py`, `crud/users.py`):

```python
# schemas.py: the allow-list, shared by the route and crud
NOTE_SORT_FIELDS = ("title", "created_at", "due_at")

# crud.py
NOTE_SORT_COLUMNS = {
    "title": SortColumn(Note.title, case_insensitive=True),
    "created_at": SortColumn(Note.created_at),
    "due_at": SortColumn(Note.due_at),  # nullable: NULLs come last
}

async def list_notes(
    db: AsyncSession, owner_id: uuid.UUID, page: SortedPageParams
) -> PageRows[Note]:
    return await paginate_sorted(
        db,
        select(Note).where(Note.owner_id == owner_id),
        key=Note.id,
        page=page,
        columns=NOTE_SORT_COLUMNS,
        count=True,
    )

# router file
NotePagination = Annotated[
    SortedPageParams, Depends(sorted_pagination(*NOTE_SORT_FIELDS))
]

async def list_notes(db: DbSession, user: CurrentUser, page: NotePagination) -> CountedPage[NoteResponse]:
    ...  # the service builds CountedPage(items=..., next_cursor=..., total=...)
```

- **Query parameters:** `limit` and `cursor` as above, and `sort`: up to three comma-separated keys `field:asc` or `field:desc`, each field once, only from the allow-list, for example `sort=due_at:asc,title:asc`. Without `sort` the order is newest first. A bad `sort` is a 422 `validation_error` at `query.sort`; a cursor of another sort (or of no sort) one at `query.cursor`.
- **Order:** the keys, each with `NULLS LAST` in both directions, then `id` descending as the tiebreaker. A text column that the list searches without case gets `case_insensitive=True` (`lower(column)`). Sort only by bounded columns (at most 255 characters): the cursor carries the last row's values and is at most 4,400 characters.
- **Page size:** `limit` is 1 to 100 like `Pagination`. An admin list whose table offers bigger pages passes `sorted_pagination(..., max_page_size=200)`; 200 is the hard cap (`SORTED_MAX_PAGE_SIZE`), so one page with its count stays a bounded query. The admin user list does this.
- **`total`:** `count=True` runs one `count(*)` over the filtered statement on every page; answer with `CountedPage`. Without it `PageRows.total` is None and the route answers with `Page`.
- **Indexes:** each sort that should be fast needs an index matching it, `(column DESC NULLS LAST, id DESC)` for a descending one. Measure first: an index on a column that changes often costs every write ([ADR 0017](adr/0017-cursor-pagination.md#amendment-2026-12-19-sorting-and-a-total-count)).
- **Keep the allow-list and the mapping equal;** a unit test that compares them catches a field the route allows but crud cannot sort (`paginate_sorted` raises `ValueError`).
- **Stable under writes:** rows created after the first page have larger keys and do not appear on the following pages; a deleted row, the cursor's own included, leaves no gap and no duplicate.
- **What it does not do:** no total count, no backward paging, no sort options. A list that needs them is a core change; ask first.
- Annotate the crud and service functions' `page` parameter with `Pagination` too: it is the validated `limit` and cursor.
- Tests: `tests/integration/core/test_pagination.py` pages a probe route over 45 rows, with inserts and a deletion between pages.

## Rate-limiting a route

A route that is expensive or can be abused (it sends mail, checks a secret, creates accounts or other costly rows) gets a rate limit from the core ([ADR 0013](adr/0013-rate-limiting-in-the-app-on-redis.md)). Nothing in the core changes for it.

Per client address or per signed-in user, add a dependency to the route and list the 429 in its `responses`:

```python
from app.core import RateLimitedError, by_ip, problem_responses, rate_limit
from app.modules.users import CurrentUser, PasswordChangeRequiredError, by_user


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    summary="Create a note",
    dependencies=[rate_limit("notes.create.user", "30/minute", key=by_user)],
    responses=problem_responses(
        Unauthorized, PasswordChangeRequiredError, 422, RateLimitedError
    ),
)
async def create_note(
    body: CreateNoteRequest, db: DbSession, current_user: CurrentUser
) -> NoteResponse: ...
```

Per value from the request (an email address, a code, a referenced object), call `hit` in the service before the work it protects, with the value normalised the way the lookup compares it:

```python
from app.core import hit


async def send_invitation(db: AsyncSession, inviter: User, email: str) -> None:
    """Invite `email`; at most 5 invitations per hour per address."""
    email = email.lower()
    await hit("notes.invite.email", "5/hour", key=email)
    ...  # lookup, insert, commit, enqueue
```

- **Policy names** are fixed, lower-case and dotted: `<module>.<action>.<key>`. They become a metric label and part of the Redis key, so never build them from input, and give every limit its own name: two limits with one name share one counter.
- **Limits** are `"<count>/<unit>"` or `"<count>/<number> <unit>s"` with the units `second`, `minute`, `hour` and `day`: `"20/minute"`, `"10/15 minutes"`. A malformed name or limit fails when the module is imported (`rate_limit`) or on the first call (`hit`).
- **Keys:** `by_ip` counts the client address from the trusted proxy (IPv6 per /64), `by_ipv6_48` the client's IPv6 /48 for a coarser second policy (IPv4 clients are not counted by it), `by_user` the signed-in user through `CurrentUser` (a request without a valid token gets 401, and an account with a pending forced password change 403, before anything is counted). Any FastAPI dependency that returns a string can be a key; a key that returns `None` skips the policy for that request. The identifier is stored only as an HMAC, so an email address as a key is fine.
- A refused request raises `RateLimitedError` (429 `rate_limited`, `Retry-After`). Do not catch it. Count before the expensive part, and before anything that would tell an attacker more than the 429 does (an account lookup, for example).
- `hit` works only in the API process: the API lifespan sets up the store, and a call from a worker task raises `NotConfiguredError`.
- When Redis fails, the check lets requests through, skips Redis for 5 s and counts them in `rate_limit_fail_open_total`. `RATE_LIMIT_ENABLED=false` turns every limit off.
- A limit must not hide a security signal: do not count requests that a security check must see, as `auth.refresh.family` counts only live refresh tokens so that a replayed rotated token always reaches reuse detection.
- Tests: the integration suite flushes Redis before each test. Choose client addresses with `behind_proxy(app)` and `forwarded_for(ip)`, and check a refusal with `assert_rate_limited(response, window=...)` from `tests/helpers.py`; `tests/integration/core/test_rate_limiting.py` shows each of them.

## Making a route idempotent

Every route that creates something or has a side effect (writes, sends mail, calls another system) accepts an `Idempotency-Key`, so a client can retry it after a lost response without doing the work twice ([ADR 0014](adr/0014-idempotency-keys-in-postgres-same-transaction.md), contract in [api.md](api.md#idempotency-keys)). Give it at least one rate limit (every keyed request writes a row) and mark it with `Idempotent` as the last entry of `dependencies`:

```python
from app.core import RateLimitedError, problem_responses, rate_limit
from app.modules.users import (
    CurrentUser,
    Idempotent,
    PasswordChangeRequiredError,
    by_user,
)


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    summary="Create a note",
    dependencies=[rate_limit("notes.create.user", "30/minute", key=by_user), Idempotent],
    responses=problem_responses(
        Unauthorized, PasswordChangeRequiredError, 422, RateLimitedError
    ),
)
async def create_note(
    body: CreateNoteRequest, db: DbSession, current_user: CurrentUser
) -> NoteResponse: ...
```

That is all. The service stays as it is: it commits its use case once, and the key row commits with it. The OpenAPI operation gets the `Idempotency-Key` header and the errors 400 `idempotency_key_invalid`, 409 `idempotency_key_in_use` and `idempotency_outcome_unknown`, and 422 `idempotency_key_reused` on its own; do not list them in `responses`.

Rules for the service and the route behind the marker:

- **Checks a replay must pass go before the marker.** A replay skips everything after the marker: the endpoint's own dependencies (`CurrentUser`, a permission check), the route and the service. The marker itself checks only the account state of the bearer token's user (active, not admin-locked, token not older than the last password change, no forced password change pending: such an account is scoped like an anonymous request, so a replay never returns it an answer stored before the restriction). So every authorisation check that must hold for a retry too (a role, a permission, a membership) is a route-level dependency listed before `Idempotent`, which is the last entry of `dependencies`. Object-level checks in the service still protect the first execution; a replay only returns the same user's earlier answer.
- **Admin routes use `AdminIdempotent`.** On a module's admin router the marker is `AdminIdempotent` (and the rate-limit key `by_admin_user`): its scope reads the admin access token, while `Idempotent` reads only public tokens and would scope every key by route. `tests/unit/core/test_idempotency.py` checks it.
- **Only for answers that depend on the user, method, path, query and body.** The key's scope is the signed-in user or, without a valid access token, the route; the fingerprint covers method, path, query and body. Other credentials (an API-key header, a cookie) are not part of either, so on such a route all their holders would share the route scope. Do not mark it.
- **The same commit point on every success path when the answer must not reveal state.** A parallel request with the same key sees the first one's key row when that request first commits: before the response is stored it gets 409 `idempotency_key_in_use`, after it a replay. If one success path commits early and another only at the end (the guard then commits the row with the response), the pair answers differently and tells the paths apart. `forgot_password` therefore commits on the unknown-address path too.
- **Never on a route whose response carries credentials** (an access or refresh token, `Set-Cookie`): a stored response is replayed to whoever repeats the request. Such a response is never stored anyway, but the route would then not be protected. GET routes and routes that are idempotent by nature (a logout) need no marker.
- **No rollback on the success path.** A `db.rollback()` discards the key row with everything else. End a read transaction, for example before Argon2, with `await db.commit()`. A rollback right before raising an error is fine: the error leaves no key, and a retry runs again.
- **No uncommitted writes left on purpose.** The guard commits after the route (for a route that wrote nothing, that commits the key row and the stored response). A route that leaves pending ORM changes gets no stored response, and the guard logs `idempotency.response_not_stored`.
- **`hit()` before the work.** A 429 is never stored: the guard deletes the key so the retry runs again. That is only correct if the limit refuses before the use case wrote anything, which the rate-limit rules already require.
- **Errors are stored once something was committed.** A refusal after an early commit (a failure counter, an audit event) is replayed to a retry instead of running again. A 5xx is never stored; a retry then gets 409 `idempotency_outcome_unknown`.
- **JSON or no body.** The fingerprint covers the raw body; a form body is not supported.
- Responses up to 64 KiB are stored; a larger one is sent but not stored.

Tests: send `headers=keyed(new_idempotency_key())` and check a replay with `assert_replayed(first, retry)`; `idempotency_rows(db)` reads the stored keys (`tests/helpers.py`). `tests/integration/modules/auth/test_idempotent_routes.py` shows each case on the built-in routes.

## Guarding organization routes

Data that belongs to one organization lives under `/orgs/{org_id}/...` and is guarded by the organization's roles, not by the platform roles ([organizations.md](organizations.md), [ADR 0023](adr/0023-organizations-roles-groups-and-resource-access.md)). To add such a route:

1. Declare the permission in `Module(permissions=...)` with `scope="organization"` and the default roles that hold it ([permissions.md](permissions.md#declaring-permissions)).
2. Give the router a prefix that holds the path parameter `org_id`: `/orgs/{org_id}/albums`. The parameter must be named `org_id`; the guard reads it.
3. List `require_org_permission(...)` after the rate limit and before `Idempotent`, and take the caller's context as `member: OrgMember`:

```python
from app.modules.organizations import (
    OrganizationNotFoundError,
    OrgMember,
    require_org_permission,
)
from app.modules.users import Idempotent, PasswordChangeRequiredError, by_user


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    summary="Create an album",
    dependencies=[
        rate_limit("photos.album_create.user", "30/minute", key=by_user),
        require_org_permission("photos:album.create"),
        Idempotent,
    ],
    responses=problem_responses(
        Unauthorized,
        PasswordChangeRequiredError,
        PermissionDeniedError,
        OrganizationNotFoundError,
        422,
        RateLimitedError,
    ),
)
async def create_album(
    org_id: uuid.UUID, body: CreateAlbumRequest, db: DbSession, member: OrgMember
) -> AlbumResponse:
    """Create an album in the organization."""
    return await service.create_album(db, member.org_id, member.user_id, body)
```

A caller who is not an active member gets 404 `organization_not_found` and a member without the permission 403 `permission_denied`. Both guards share one resolution per request. `member.access.permissions` lists every permission the member holds, the `.own` variants included, for a check the dependency cannot make (the caller owns the object).

4. Give the table an `org_id` column (a foreign key to `organizations.id`, indexed) and a row-level security policy in the revision, written by hand ([database.md → Row-level security](database.md#row-level-security)). A route gets the binding from `OrgMember`, so the service calls no `bind_org`; a task that works on the organization's rows calls `bind_org(db, org_id)` before it reads or writes them. Filter by `org_id` in crud anyway: the policy is the second line.
5. Test: a non-member gets 404, a member without the permission gets 403, and a query without the `org_id` filter returns only the bound organization's rows.

`organizations` sits left of your modules in the import order, so you import it freely; it never imports you.

## More module features

| Need | How |
|---|---|
| A FastAPI dependency | `dependencies.py` with `Annotated` aliases, for example `CurrentUser` in `src/app/modules/users/dependencies.py` |
| Email | Put Jinja templates into `templates/` (never `base.html`; that is the core layout in `src/app/core/templates/`) and call `send_templated_email(..., template_dir=...)` from a task. It returns `False` when mail is not configured. See `src/app/modules/users/service/mail.py` |
| Caching | `@cached(ttl, key)` and `invalidate(pattern)` from `app.core`; the key holds every input that changes the result, `{user_id}` included ([redis.md](redis.md)) |
| Lists | `Pagination`, `paginate` and `Page` from `app.core`, see [Listing with pagination](#listing-with-pagination); a client-chosen sort and a total: `sorted_pagination`, `paginate_sorted`, `CountedPage`, see [Sorting and counting](#sorting-and-counting) |
| Rate limits | `rate_limit(...)` on a route or `hit(...)` in a service, see [Rate-limiting a route](#rate-limiting-a-route) |
| Safe retries | `Idempotent` from `app.modules.users` on every route that creates something or has a side effect, see [Making a route idempotent](#making-a-route-idempotent) |
| Platform permissions | Declare `Permission` in the `Module` and check it with `require_platform_permission` from `app.modules.users`, see [permissions.md](permissions.md) |
| Organization permissions and data | `require_org_permission` and `OrgMember` from `app.modules.organizations`, an `org_id` column and a row-level security policy on the table, see [Guarding organization routes](#guarding-organization-routes) |
| Flags and settings that change at runtime | `Module.flags` and `Module.runtime_settings`, see [runtime-config.md](runtime-config.md) |
| User events, a new environment setting | Not offered for user events. A new environment setting is an edit to `src/app/core/config.py`, which needs the owner's approval. Do not build workarounds. |

If a task seems to need an edit to the core, stop and ask: either the core has a gap, which is a core change with an ADR, or the code belongs in a module.
