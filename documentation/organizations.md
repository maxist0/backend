# Organizations

How users group into organizations, how an organization's roles are assigned and how a route checks them. Form: explanation and reference, with how-to sections for guarding a module's organization routes. The decision is [ADR 0023](adr/0023-organizations-roles-groups-and-resource-access.md); the platform side is in [permissions.md](permissions.md). Roadmap item M1.2, slice 1.

Slice 1 is built: organizations, memberships, the four default roles, role assignments to users, the owner rules, `require_org_permission` and row-level security. Invitations, custom roles and groups follow in later slices ([What comes later](#what-comes-later)).

## What there is

| Concept | Meaning |
|---|---|
| Organization | a customer's workspace. A user is in none, one or many; signing up without one is the default |
| Membership | a user belongs to an organization for a time range. It grants nothing by itself; its end ends every right in the organization |
| Default role | `owner`, `admin`, `member`, `guest`: four rows per organization, created with it and never changed. What each holds is computed from the module declarations ([permissions.md](permissions.md#declaring-permissions)), so it is the same in every organization |
| Role assignment | a member holds a role for a time range, with a reason and a history. A member can hold several roles; their permissions are the union of the closures |
| Organization permission | a name `<module>:<resource>.<action>` with scope `organization`. It is never in a token and always read from PostgreSQL |

A platform role never implies an organization permission: platform staff reach a tenant's data only by impersonating a member (Roadmap M1.3, [ADR 0022](adr/0022-permissions-platform-roles-and-declared-permissions.md#impersonation-built-with-m13-and-m26)).

## Where the parts live

| Part | Where | Why there |
|---|---|---|
| `bind_org`, `OrgBoundSession`, `ORG_SETTING` | core, `src/app/core/database.py` | every module with organization tables needs them; the core imports no module |
| `RESOLVE_SECONDS`, `count_denied` | core, `src/app/core/permissions/resolve.py` | one metric for the platform and the organization check |
| `OrgRole` (the role set), the closures `registry.org_role_permissions` | core, `contract/roles.py` and `registry.py` | the module contract |
| Tables, crud, services, the 13 routes, the errors, `OrgMember`, `require_org_permission` | module `organizations`, `src/app/modules/organizations/` | it sits right of `permissions` in the import order and needs `CurrentUser` from `users` |
| Audit events `organizations.*` | module `organizations`, `service/_shared.py` | written with `record_audit` in the use case's transaction |

The module has a kill switch (`module.organizations.enabled`): while an operator switches it off, its routes answer 503 `module_disabled` ([runtime-config.md](runtime-config.md#kill-switches)).

## Default roles

The module declares five organization permissions. A default role holds a permission when the declaration names it; `owner` holds every organization permission, those of later modules included; `guest` holds none of these five.

| Permission | Implies | Sensitive | `admin` | `member` |
|---|---|---|---|---|
| `organizations:organization.update` | | no | yes | no |
| `organizations:member.read` | | no | yes | yes |
| `organizations:member.remove` | `organizations:member.read` | yes | yes | no |
| `organizations:role.read` | | no | yes | yes |
| `organizations:role.assign` | `organizations:role.read` | yes | yes | no |

`sensitive` is catalogue data until Roadmap M1.3 adds the step-up: assigning a role that holds a sensitive permission needs no recent second factor today. The role rows carry a `name` (`Owner`, `Admin`, `Member`, `Guest`) and a `key`; the frontend translates by `key`.

## Tables

Four tables, all in the module `organizations` (`src/app/modules/organizations/models.py`). Primary keys are UUIDv7. The revision is `5643424e95fc` ([database.md](database.md#schema-organizations-module-organizations)).

| Table | Holds | Row-level security |
|---|---|---|
| `organizations` | id, name, `created_by` (restrict: accounts are anonymised, not deleted) | no |
| `memberships` | organization, user, `valid` (`tstzrange`), `ended_at`, `ended_by`, `end_reason` | no |
| `org_roles` | the organization's roles: `builtin_key` (`owner`, `admin`, `member`, `guest`, or empty for custom roles), name, description, `max_holders`, `deleted_at` | yes |
| `org_role_assignments` | role, principal type (`user`), principal id, `valid`, granted by and why, the revoke columns | yes |

`max_holders`, `deleted_at` and the empty `builtin_key` are there for custom roles (slice 3); the principal type gains `group` with slice 4. Slice 1 writes only default roles and user principals.

- **History.** Memberships and assignments are never deleted: `app_rw` has no `DELETE` and no `TRUNCATE` on them. Leaving, removal or revoking ends the range and fills the `ended_*` or revoke columns, so the table is the history. A status is derived: `scheduled`, `active`, `ended` or `revoked`, as for platform roles ([permissions.md](permissions.md#the-table)).
- **Free text.** `grant_reason`, `revoke_reason` and `end_reason` stay in the tables and are never copied into audit details.
- **One row per default role.** A partial unique index on (`org_id`, `builtin_key`) where `builtin_key` is set.
- **Every foreign key and filter column is indexed.** `memberships` has (`user_id`, `id`) for "my organizations" and (`org_id`, `id`) for "members of an organization", both paged by id.

### Which tables are isolated

Only a table inside one organization has a policy. `org_roles` and `org_role_assignments` do now; the tables of later modules that hold an organization's data will.

`organizations` and `memberships` have none, on purpose: they are the index for lookups across organizations ("which organizations is this user in", "is this user a member here"). A policy on them would have to be bypassed for exactly those queries. Instead every query on them filters by the user or the organization explicitly (`crud.py`), and the one dependency that guards the routes reads `memberships` before it binds the session.

For that reason `GET /orgs` lists memberships without roles: row-level security hides the assignments of every other organization by design. A client reads the roles of one organization from [`members/me/permissions`](#routes).

### Row-level security

A policy lets a session see and write only the rows whose `org_id` equals the organization it is bound to. The binding is the transaction-local setting `app.org_id`:

- `bind_org(db, org_id)` (`app.core`) stores the id on the session (`db.info`) and runs `SELECT set_config('app.org_id', :org_id, true)`. The third argument makes it transaction-local, so it works behind PgBouncer in transaction mode.
- A service may commit more than once per request, and the setting ends with each transaction. The session factory therefore builds `OrgBoundSession`, which applies the stored id again in the `after_begin` event of every later transaction. A session that was never bound sees no row of an isolated table.
- The policy is `org_id = NULLIF(current_setting('app.org_id', true), '')::uuid`, both `USING` and `WITH CHECK`. After a transaction-local setting ends, `current_setting` returns `''` and not NULL on that connection, and `''::uuid` is an error. `NULLIF` turns it into NULL, which matches no row.
- `app_rw` and `app_ro` are `NOBYPASSRLS` (`db bootstrap`, `db check` verifies it). The owner `app_owner` bypasses the policies, so migrations and the test cleanup see every row. A read-only tool on `app_ro` sees no row of an isolated table unless it sets `app.org_id` itself.

The routes never call `bind_org` themselves: `OrgMember` does it ([Checking](#checking)). The one service that binds by hand is `create_organization`, which has no `OrgMember` because the organization does not exist yet; it binds before it inserts the role rows. The convention for module tables and the policy template are in [database.md → Row-level security](database.md#row-level-security).

Crud functions on isolated tables still filter by `org_id`. The policy is the second line: a query that forgets the filter returns only the current organization's rows.

## Checking

A route under `/orgs/{org_id}/...` needs three things, in this order: the caller is an active member, the caller holds the permission, a retry is safe. They are one dependency each, and the route's path parameter must be named `org_id`.

| Dependency | Use it for |
|---|---|
| `OrgMember` | a route parameter: the signed-in, active member of the organization in the path. Gives `member.org_id`, `member.user_id` and `member.access` (`role_ids`, `permissions`, `owner`) |
| `MemberOnly` | the same check in a route's `dependencies`, when the route needs no context |
| `require_org_permission(name)` | a route's `dependencies`: the member holds the organization permission `name` |

`OrgMember`, `MemberOnly`, `require_org_permission` and `OrganizationNotFoundError` (for a route's `responses`) are exported by `app.modules.organizations`. Deny by default: a route without `require_org_permission` is checked for membership only.

```python
@router.post(
    "/{org_id}/role-assignments",
    status_code=status.HTTP_201_CREATED,
    summary="Assign a role",
    dependencies=[
        rate_limit("organizations.role_assign.user", "30/minute", key=by_user),
        require_org_permission("organizations:role.assign"),
        Idempotent,
    ],
    responses=problem_responses(...),
)
async def assign_role(
    org_id: uuid.UUID,
    body: Annotated[CreateRoleAssignmentRequest, Body()],
    db: DbSession,
    registry: RegistryDep,
    member: OrgMember,
) -> RoleAssignmentResponse: ...
```

List `require_org_permission` after the rate limit and before `Idempotent`, so a replay is checked too ([module-features.md](module-features.md#making-a-route-idempotent)). `create_app()` refuses to start when a route names a permission no module declares or one of platform scope (`check_route_permissions`).

### What the check does

1. `CurrentUser` answers first: 401 `unauthorized`, or 403 `password_change_required`.
2. The membership is read: active means not ended and `valid` contains the database clock's now. A user who is not an active member gets 404 `organization_not_found`, and so does an organization that does not exist. One answer, so the existence of an organization is not revealed.
3. The session is bound to the organization (`bind_org`).
4. The member's active assignments are joined to their roles and the permissions are the union of the registry's precomputed closures (`registry.org_role_permissions`). Nothing is computed per request but the union. The owner role holds everything.
5. A member without the permission gets 403 `permission_denied`.

404 comes before 403, so a non-member learns nothing about the permission. A refusal counts in `authz_denied_total{permission}`; the 404 for a non-member does not. Neither writes an audit event.

### One resolution per request

`get_org_member` is a FastAPI dependency, and FastAPI caches a dependency for the request. `OrgMember` as a parameter, `MemberOnly` and every `require_org_permission` of the route share one result, so the membership is read, the session is bound and the permissions are resolved once, however many guards the route lists.

There is no permission cache. An organization permission is read from PostgreSQL on every protected request: the membership lookup, the binding, and one indexed query for the roles. The reasons (owner decision of 2026-12-12):

- the answer is always correct inside the transaction that uses it;
- time boundaries are exact: a role that ends or starts takes effect on the next request, to the second, without a job;
- there is no invalidation path that could leave a revoked permission alive;
- there is no Redis special case: a Redis outage changes nothing here.

The cost is one indexed query per protected request. The histogram `authz_resolve_seconds{scope}` (`organization`, `platform`) measures the resolution, the roles query and the union, so a cache is introduced only when it shows a need ([README Known issue 44](../README.md#known-issues), [monitoring.md](monitoring.md#api-metrics)).

Outside a route, `service.resolve_access(db, registry, org_id, user_id)` returns the same `Access`; the caller has checked the membership and bound the session.

### Guarding a module's organization routes

A module that owns organization data does this:

1. Declare the permissions with scope `organization` in `Module(permissions=...)` and name the default roles that hold them ([permissions.md](permissions.md#declaring-permissions)).
2. Give the router the prefix `/orgs/{org_id}/<noun>`, so the path parameter is `org_id`.
3. List `require_org_permission("<module>:<resource>.<action>")` before `Idempotent` on every route that needs a permission. A route that only needs membership takes `member: OrgMember`.
4. Pass `member.org_id` to the service. The session is already bound, so the service calls no `bind_org`; a task that works on the organization's rows calls `bind_org(db, org_id)` first.
5. Give every table that holds an organization's data an `org_id` column and the policy ([database.md → Row-level security](database.md#row-level-security)). Filter by `org_id` in crud as well.

For a permission with `own=True`, `require_org_permission("photos:photo.delete")` passes only a member who holds the full permission. A member who holds only the `.own` variant is checked in the service: `"photos:photo.delete.own" in member.access.permissions` and the object's owner is the caller. The module defines ownership ([permissions.md](permissions.md#declaring-permissions)).

An app module imports `OrgMember` and `require_org_permission` from `app.modules.organizations`. Import order: `core ← users ← auth ← permissions ← organizations ← app modules`.

## Rules

The service applies these. A refusal is an `AppError` with a stable `code`. Assigning, revoking and removing lock the organization row first (`SELECT ... FOR NO KEY UPDATE`, `lock_organization`), so the owner rules cannot be raced by two requests; lock order in [authentication.md → Serialisation](authentication.md#serialisation).

| Rule | Refusal |
|---|---|
| **Nobody changes their own assignments.** Assigning or revoking one's own role, or removing oneself (use leave) | 403 `own_role_assignment` |
| **No escalation.** A caller who is not an owner assigns or revokes only roles whose permissions they hold themselves | 403 `role_exceeds_own_permissions` |
| **Only owners handle owners.** Only an owner assigns or revokes the `owner` role, or removes a member who is an owner | 403 `owner_only` |
| **The target is an active member.** A role goes only to an active member | 409 `not_a_member` |
| **No overlap.** A member cannot hold the same role twice for overlapping ranges; different roles may overlap | 409 `role_assignment_overlap` |
| **A valid range.** The end must be after the start | 400 `invalid_validity_range` |
| **A last owner stays.** At least one owner assignment to a user, without an end date, must remain: revoking it, removing its holder or its holder leaving is refused | 409 `last_owner` |
| The role or assignment exists in this organization | 404 `role_not_found`, 404 `role_assignment_not_found` (unknown, revoked or ended) |

Details that are easy to get wrong:

- **A clamped start.** A start in the past counts as now, so the history never claims a role was held before it was granted. An empty start means now; a later start schedules the role. "Now" is the database clock (`database_now`, PostgreSQL's `now()`), the clock every check compares with; the application clock could run ahead and make a fresh grant look scheduled to the next request.
- **Revoking** an active assignment ends its range at now; revoking a scheduled one keeps its range and marks it revoked, so it never starts.
- **What counts as an owner.** The last-owner rule counts owner assignments that are active now and open-ended, of users whose membership is active and open-ended. An owner whose membership has an end date does not count.
- **A membership ends every right.** Leaving or removal ends the membership's range at now and revokes every open assignment of the user in the organization, with the revoke reason `membership_ended`, in the same transaction. Each revoked assignment writes its own `role_revoked` event.
- **Removal needs a permission, leaving does not.** Removing another member needs `organizations:member.remove`; any member may leave. Removal has no escalation check beyond the owner rule: a member with `member.remove` can remove an admin, but not an owner.
- **The founder** of an organization becomes its first member and holds the `owner` role from the start, without an end.

### Audit events

Each change writes an audit event in the caller's transaction, with the organization as `org_id` and the caller as actor ([audit.md](audit.md#writing-an-event)).

| Event | Target | `details` |
|---|---|---|
| `organizations.organization_created` | | none |
| `organizations.organization_renamed` | | none |
| `organizations.member_removed`, `organizations.member_left` | the member | `membership_id` |
| `organizations.role_assigned` | the member | `assignment_id`, `role_id`, `starts_at`, `ends_at` |
| `organizations.role_revoked` | the member | `assignment_id`, `role_id` |

## Routes

All routes sit under `<API_PREFIX>/orgs` (`/api/v1/orgs`) and are in the OpenAPI document. Every route that has `{org_id}` answers 404 `organization_not_found` to a non-member, and every bearer route can answer 401 `unauthorized` and 403 `password_change_required`; the table lists the other codes. Writes carry a rate limit and `Idempotent`.

| Route | Needs | Does |
|---|---|---|
| `GET /orgs` | signed in | the caller's active memberships, newest first, cursor pagination: `id`, `name`, `joined_at`, `member_until`. No roles |
| `POST /orgs` | signed in; 10 an hour a user | founds an organization with its four default roles; the caller becomes member and owner. 201. 429 |
| `GET /orgs/{org_id}` | member | the organization |
| `PATCH /orgs/{org_id}` | `organizations:organization.update` | renames it. 403 `permission_denied`, 429 |
| `GET /orgs/{org_id}/members` | `organizations:member.read` | active members with username, display name and the ids of their active roles, newest first, cursor pagination |
| `DELETE /orgs/{org_id}/members/{user_id}` | `organizations:member.remove` | ends the membership and revokes the roles. 204. 403 `own_role_assignment`, `owner_only`; 404 `member_not_found`; 409 `last_owner`; 429 |
| `POST /orgs/{org_id}/members/me/leave` | member | the same for the caller. 204. 409 `last_owner`; 429 |
| `GET /orgs/{org_id}/members/me/permissions` | member | `roles` (ids) and `permissions` (every organization permission held, implications and `.own` variants included). The frontend shows only what these allow |
| `GET /orgs/{org_id}/roles` | `organizations:role.read` | the organization's roles with every permission each holds: `id`, `key`, `name`, `description`, `builtin`, `permissions` |
| `GET /orgs/{org_id}/role-assignments` | `organizations:role.read` | assignments, newest first, cursor pagination. Filters `user_id`, `role_id`; `include_closed=true` adds revoked and ended ones, which is the history |
| `POST /orgs/{org_id}/role-assignments` | `organizations:role.assign` | gives a member a role: `user_id`, `role_id`, optional `starts_at`, `ends_at`, `reason` (at most 500 characters). 201. 400 `invalid_validity_range`; 403 `own_role_assignment`, `owner_only`, `role_exceeds_own_permissions`; 404 `role_not_found`; 409 `not_a_member`, `role_assignment_overlap`; 429 |
| `POST /orgs/{org_id}/role-assignments/{assignment_id}/revoke` | `organizations:role.assign` | ends or cancels an assignment, optional `reason`. 200 with the assignment. 403 `own_role_assignment`, `owner_only`, `role_exceeds_own_permissions`; 404 `role_assignment_not_found`; 409 `last_owner`; 429 |
| `GET /orgs/{org_id}/permissions/catalogue` | `organizations:role.read` | the organization permissions of the switched-on modules, grouped by module and resource, with `description`, `implies`, `own`, `sensitive` and the default roles that hold each, for the role matrix. The path is spelled `catalogue`, like the platform catalogue ([permissions.md](permissions.md#declaring-permissions)) |

An assignment in a response shows `status` (`scheduled`, `active`, `ended`, `revoked`), `starts_at`, `ends_at`, `granted_by`, `grant_reason`, `created_at` and the revoke columns. The module adds read-only sqladmin views of organizations and memberships. The role tables have no view, because the admin session is not bound to an organization.

## What comes later

| Item | What |
|---|---|
| M1.2 slice 2 | invitations: table `invitations`, `POST /invitations/lookup` and `/accept` in this module (not under `/auth`, because `auth` sits left of `organizations` and the code follows the URL, [ADR 0032](adr/0032-code-follows-the-url-split.md)); the frontend changes two URLs |
| M1.2 slice 3 | custom roles (`org_role_permissions`, `org_role_changes`), holder limits, role-edit preview, the transfer endpoint, the report of stored permission names the registry no longer knows and the helper that renames a permission in stored roles, and the bounds as runtime settings |
| M1.2 slice 4 | groups (`org_groups`, `org_group_members`), role assignments to groups, the explain endpoint |
| M1.3 | step-up for `sensitive` permissions, impersonation |
| M1.4 | organization deletion, with the account's grace period; account deletion keeps assignment rows |
| M1.6 | resource grants, `authorize` and `visible_to` ([ADR 0023](adr/0023-organizations-roles-groups-and-resource-access.md#resource-access)) |

Each slice is reviewed before the next starts.

## Related

- [ADR 0023](adr/0023-organizations-roles-groups-and-resource-access.md), [ADR 0022](adr/0022-permissions-platform-roles-and-declared-permissions.md)
- [permissions.md](permissions.md): declarations, platform roles
- [database.md → Row-level security](database.md#row-level-security)
- [modules.md](modules.md), [module-features.md](module-features.md)
- [roadmap.md → M1.2](roadmap.md#m12-organizations)
