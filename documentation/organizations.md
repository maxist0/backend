# Organizations

How users group into organizations, how an organization's roles are assigned and how a route checks them. Form: explanation and reference, with how-to sections for guarding a module's organization routes. The decision is [ADR 0023](adr/0023-organizations-roles-groups-and-resource-access.md); the platform side is in [permissions.md](permissions.md). Roadmap item M1.2, all four slices.

M1.2 is built: organizations, memberships, the four default roles, role assignments, the owner rules, `require_org_permission` and row-level security (slice 1), [invitations](#invitations) (slice 2), [custom roles](#custom-roles) with holder limits, the edit preview and the [transfer](#transferring-a-role) (slice 3), and [groups](#groups) with the [explain](#explaining-a-permission) endpoint (slice 4). Resource access follows with M1.6 ([What comes later](#what-comes-later)).

## What there is

| Concept | Meaning |
|---|---|
| Organization | a customer's workspace. A user is in none, one or many; signing up without one is the default |
| Membership | a user belongs to an organization for a time range. It grants nothing by itself; its end ends every right in the organization |
| Default role | `owner`, `admin`, `member`, `guest`: four rows per organization, created with it and never changed. What each holds is computed from the module declarations ([permissions.md](permissions.md#declaring-permissions)), so it is the same in every organization |
| Custom role | a role an organization creates: a name, ticked organization permissions and an optional holder limit ([Custom roles](#custom-roles)) |
| Group | a set of the organization's members for time ranges; a role assigned to a group reaches each of its active members ([Groups](#groups)) |
| Role assignment | a member or a group holds a role for a time range, with a reason and a history. A member can hold several roles, directly and through groups; their permissions are the union of the closures |
| Invitation | an offer to one email address to join with one role. It creates no account and no session: the invited person signs in or registers through `auth` first, then accepts ([Invitations](#invitations)) |
| Organization permission | a name `<module>:<resource>.<action>` with scope `organization`. It is never in a token and always read from PostgreSQL |

A platform role never implies an organization permission: platform staff reach a tenant's data only by impersonating a member (Roadmap M1.3, [ADR 0022](adr/0022-permissions-platform-roles-and-declared-permissions.md#impersonation-built-with-m13-and-m26)).

## Where the parts live

| Part | Where | Why there |
|---|---|---|
| `bind_org`, `OrgBoundSession`, `ORG_SETTING` | core, `src/app/core/database.py` | every module with organization tables needs them; the core imports no module |
| `RESOLVE_SECONDS`, `count_denied` | core, `src/app/core/permissions/resolve.py` | one metric for the platform and the organization check |
| `OrgRole` (the role set), the closures `registry.org_role_permissions` | core, `contract/roles.py` and `registry.py` | the module contract |
| Tables, crud, services, the 35 routes, the errors, `OrgMember`, `require_org_permission` | module `organizations`, `src/app/modules/organizations/` | it sits right of `permissions` in the import order and needs `CurrentUser` from `users` |
| The report of stored permission names no module declares | module `organizations`, the router's `lifespan` (`router/__init__.py`) and `service/roles.py` | FastAPI runs a router's lifespan inside the app's, so the module needs no core hook |
| `org_role_permission_names()` | database function, revision `003b23b151c8` | reads across organizations for the report, past row-level security ([database.md](database.md#row-level-security)) |
| Audit events `organizations.*` | module `organizations`, `service/_shared.py` | written with `record_audit` in the use case's transaction |
| The invitation mail and the invitation cleanup | module `organizations`, `tasks.py`, `service/invitation_mail.py`, `service/cleanup.py` | tasks of the module, run by the worker |
| `FRONTEND_INVITATION_PATH` | core, `src/app/core/config.py` | the settings of the link pages sit together ([README → Configuration](../README.md#configuration)) |
| `verify_email_by_invitation` | module `users`, `service/email.py` | the address is the account's: only `users` writes `is_email_verified` |

The module has a kill switch (`module.organizations.enabled`): while an operator switches it off, its routes answer 503 `module_disabled` ([runtime-config.md](runtime-config.md#kill-switches)).

## Default roles

The module declares nine organization permissions. A default role holds a permission when the declaration names it; `owner` holds every organization permission, those of later modules included; `guest` holds none of these nine.

| Permission | Implies | Sensitive | `admin` | `member` |
|---|---|---|---|---|
| `organizations:organization.update` | | no | yes | no |
| `organizations:member.read` | | no | yes | yes |
| `organizations:member.remove` | `organizations:member.read` | yes | yes | no |
| `organizations:role.read` | | no | yes | yes |
| `organizations:role.assign` | `organizations:role.read` | yes | yes | no |
| `organizations:member.invite` | `organizations:member.read`, `organizations:role.read` | no | yes | no |
| `organizations:role.manage` | `organizations:role.read` | yes | yes | no |
| `organizations:group.read` | | no | yes | yes |
| `organizations:group.manage` | `organizations:group.read` | yes | yes | no |

`sensitive` is catalogue data until Roadmap M1.3 adds the step-up: assigning a role that holds a sensitive permission, or editing a custom role that holds one, needs no recent second factor today. `member.invite` is not sensitive: an invitation grants nothing until the invited person accepts, and it cannot carry the `owner` role. The role rows carry a `name` (`Owner`, `Admin`, `Member`, `Guest`) and a `key`; the frontend translates by `key`.

## Tables

Nine tables, all in the module `organizations` (`src/app/modules/organizations/models.py`). Primary keys are UUIDv7. The revisions are `5643424e95fc` (the first four), `8f79f00593bc` (`invitations`), `003b23b151c8` (custom roles) and `a279fa6b3df4` (groups), see [database.md](database.md#schema-organizations-module-organizations).

| Table | Holds | Row-level security |
|---|---|---|
| `organizations` | id, name, `created_by` (restrict: accounts are anonymised, not deleted) | no |
| `memberships` | organization, user, `valid` (`tstzrange`), `ended_at`, `ended_by`, `end_reason` | no |
| `invitations` | organization, address, role, inviter, the token's hash, expiry, how it ended ([Invitations](#invitations)) | no |
| `org_roles` | the organization's roles: `builtin_key` (`owner`, `admin`, `member`, `guest`, or empty for custom roles), name (unique regardless of case among the roles not deleted), description, `max_holders`, `deleted_at` | yes |
| `org_role_permissions` | the permissions ticked for a custom role, never their implications | yes |
| `org_role_changes` | every change of a custom role: action, who, `diff`, reason | yes |
| `org_role_assignments` | role, principal type (`user` or `group`), principal id, `valid`, granted by and why, the revoke columns | yes |
| `org_groups` | the organization's groups: name (unique regardless of case among the groups not deleted), description, `deleted_at` | yes |
| `org_group_members` | group, user, `valid`, added by, the removal columns | yes |

- **History.** Memberships, assignments, group member rows and role changes are never deleted: `app_rw` has no `DELETE` and no `TRUNCATE` on them (on `org_role_changes` no `UPDATE` either), and groups are soft deleted. Invitations are the exception: `app_rw` keeps `DELETE` on them, and a daily task deletes old rows ([Cleanup](#cleanup)). Leaving, removal or revoking ends the range and fills the `ended_*` or revoke columns, so the table is the history. A status is derived: `scheduled`, `active`, `ended` or `revoked`, as for platform roles ([permissions.md](permissions.md#the-table)).
- **Free text.** `grant_reason`, `revoke_reason` and `end_reason` stay in the tables and are never copied into audit details.
- **One row per default role.** A partial unique index on (`org_id`, `builtin_key`) where `builtin_key` is set.
- **Every foreign key and filter column is indexed.** `memberships` has (`user_id`, `id`) for "my organizations" and (`org_id`, `id`) for "members of an organization", both paged by id.

### Which tables are isolated

Only a table inside one organization has a policy. `org_roles`, `org_role_permissions`, `org_role_changes`, `org_role_assignments`, `org_groups` and `org_group_members` do now; the tables of later modules that hold an organization's data will.

`organizations`, `memberships` and `invitations` have none, on purpose: they are the index for lookups across organizations ("which organizations is this user in", "is this user a member here", "which invitation does this token open", "which invitations are addressed to this address"). A policy on them would have to be bypassed for exactly those queries. Instead every query on them filters explicitly (`crud.py`): by the user, the organization, the token's hash, or the address together with the invitation's id. The one dependency that guards the routes reads `memberships` before it binds the session.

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
4. One query reads the roles the member holds now: the active assignments to the member, and those to every group the member is an active member of (the group not deleted, the membership of the organization active), with the ticked permissions of custom roles. A default role holds the registry's precomputed closure (`registry.org_role_permissions`); a custom role holds the union of `registry.permission_closure` of its ticked names that the registry still knows as organization permissions. The permissions are the union. The owner role holds everything.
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

An app module imports `OrgMember` and `require_org_permission` from `app.modules.organizations`. Import order: `core ← users ← auth ← permissions ← organizations ← audit ← config ← admin ← app modules`.

## Rules

The service applies these. A refusal is an `AppError` with a stable `code`. Assigning, revoking and removing lock the organization row first (`SELECT ... FOR NO KEY UPDATE`, `lock_organization`), so the owner rules cannot be raced by two requests; lock order in [authentication.md → Serialisation](authentication.md#serialisation).

| Rule | Refusal |
|---|---|
| **Nobody changes their own assignments.** Assigning or revoking one's own role, assigning or revoking a role of a group one is an active or scheduled member of, or removing oneself (use leave). The holder's own transfer is the one exception ([Transferring a role](#transferring-a-role)) | 403 `own_role_assignment` |
| **No escalation.** A caller who is not an owner assigns or revokes only roles whose permissions they hold themselves | 403 `role_exceeds_own_permissions` |
| **Only owners handle owners.** Only an owner assigns or revokes the `owner` role, or removes a member who is an owner | 403 `owner_only` |
| **No escalation when removing.** A caller who is not an owner removes only a member whose permissions are a subset of the caller's own (owners exempt) | 403 `member_exceeds_own_permissions` |
| **The target is an active member.** A role goes only to an active member | 409 `not_a_member` |
| **No overlap.** A member or a group cannot hold the same role twice for overlapping ranges; different roles may overlap | 409 `role_assignment_overlap` |
| **Holder limit.** A role with `max_holders` counts the user assignments, not revoked, whose ranges overlap the new one, under a row lock on the role; the same applies when an invitation is accepted | 409 `role_limit_reached` |
| **Owners are users.** The `owner` role is never assigned to a group | 400 `owner_not_assignable_to_group` |
| **Limited roles are for users.** A role with `max_holders` is never assigned to a group, because group changes would bypass the count | 409 `role_has_holder_limit` |
| The group exists in this organization and is not deleted | 404 `group_not_found` |
| **A valid range.** The end must be after the start | 400 `invalid_validity_range` |
| **A last owner stays.** At least one owner assignment to a user, without an end date, must remain: revoking it, removing its holder or its holder leaving is refused | 409 `last_owner` |
| The role or assignment exists in this organization | 404 `role_not_found`, 404 `role_assignment_not_found` (unknown, revoked or ended) |

Details that are easy to get wrong:

- **A clamped start.** A start in the past counts as now, so the history never claims a role was held before it was granted. An empty start means now; a later start schedules the role. "Now" is the database clock (`database_now`, PostgreSQL's `now()`), the clock every check compares with; the application clock could run ahead and make a fresh grant look scheduled to the next request.
- **Revoking** an active assignment ends its range at now; revoking a scheduled one keeps its range and marks it revoked, so it never starts.
- **What counts as an owner.** The last-owner rule counts owner assignments that are active now and open-ended, of users whose membership is active and open-ended. An owner whose membership has an end date does not count.
- **A membership ends every right.** Leaving or removal ends the membership's range at now, ends the user's open group memberships (`remove_reason` `membership_ended`, one `group_member_removed` event each) and revokes every open assignment of the user in the organization, with the revoke reason `membership_ended`, in the same transaction. Each revoked assignment writes its own `role_revoked` event.
- **Removal needs a permission, leaving does not.** Removing another member needs `organizations:member.remove`; any member may leave. Removal follows the no-escalation rule: the service checks the owner first (`owner_only`, an explicit check, because `admin` and `owner` hold the same permissions today and the subset test alone would let an admin remove an owner), then that the target's permissions, those of their groups included, are a subset of the caller's (`member_exceeds_own_permissions`). Leaving has no such check.
- **The founder** of an organization becomes its first member and holds the `owner` role from the start, without an end.

### Audit events

Each change writes an audit event in the caller's transaction, with the organization as `org_id` and the caller as actor ([audit.md](audit.md#writing-an-event)).

| Event | Target | `details` |
|---|---|---|
| `organizations.organization_created` | | none |
| `organizations.organization_renamed` | | none |
| `organizations.member_removed`, `organizations.member_left` | the member | `membership_id` |
| `organizations.role_assigned` | the member (none for a group) | `assignment_id`, `role_id`, `starts_at`, `ends_at`; `group_id` for a group |
| `organizations.role_revoked` | the member (none for a group) | `assignment_id`, `role_id`; `group_id` for a group |
| `organizations.role_transferred` | the giver | `assignment_id` (the giver's), `to_assignment_id`, `role_id`, `at`; the receiver's new assignment writes `role_assigned` |
| `organizations.role_created`, `organizations.role_updated` | | `role_id`; `permissions_added`, `permissions_removed` (comma-separated names) when there are any; `max_holders` when it is set or changed |
| `organizations.role_deleted` | | `role_id` |
| `organizations.group_created`, `organizations.group_updated` | | `group_id` |
| `organizations.group_deleted` | | `group_id`, `members_removed`, `assignments_revoked`; each revoked assignment writes `role_revoked` |
| `organizations.group_member_added` | the member | `group_id`, `group_member_id`, `starts_at`, `ends_at` |
| `organizations.group_member_removed` | the member | `group_id`, `group_member_id` |
| `organizations.invitation_created` | | `invitation_id`, `role_id` |
| `organizations.invitation_revoked` | | `invitation_id` |
| `organizations.invitation_accepted` | the joining user | `invitation_id`, `membership_id`, `assignment_id`, `role_id` |
| `organizations.invitation_declined` | the declining user | `invitation_id` |

Role and group names, descriptions and reasons are free text and stay in their tables (`org_role_changes` keeps the reason of a role change). No invitation event holds the invited address. Accepting by token that verifies the address also writes `users.email_verified` with `reason: invitation` ([authentication.md](authentication.md#emails)).

## Custom roles

An organization creates roles of its own beside the four default roles. Form: explanation and reference. Decisions: [ADR 0023](adr/0023-organizations-roles-groups-and-resource-access.md#roles) and its [amendments of 2026-12-19](adr/0023-organizations-roles-groups-and-resource-access.md#amendments-2026-12-19). Code: `service/custom_roles.py`, `service/roles.py`.

### What a custom role holds

- A custom role stores only the permissions ticked for it (`org_role_permissions`), never their implications. Resolving it unions `registry.permission_closure` of each ticked name, so a module that adds an implication later changes what the role holds without a migration.
- A ticked name must be a declared organization permission when it is submitted; the `.own` variants count. Anything else is 400 `unknown_permission`, and the problem lists the names in `permissions`.
- A stored name that no module declares any more (a module removed or renamed it) is ignored when resolving: the role holds less, never more (fail closed). The API reports such names when it starts ([below](#stored-names-the-registry-no-longer-knows)).
- `GET /orgs/{org_id}/roles` shows each role with every permission it holds (`permissions`, implications included), its `ticked_permissions` and `max_holders`. `ticked_permissions` is the stored list without implications, the one to edit and send back; it leaves out names no module declares any more, so a round trip never fails on them, and it is `null` for default roles. A client that sent `permissions` back instead would store the closure, and a later change of a module's `implies` would no longer reach the role. Default roles come first, then the custom roles, oldest first.

### Rules

| Rule | Refusal |
|---|---|
| **Default roles are fixed.** Editing or deleting one, or previewing an edit of one | 403 `builtin_role_immutable` |
| **No escalation.** A caller who is not an owner creates, edits and deletes only roles whose permissions (before and after the edit) they hold themselves | 403 `role_exceeds_own_permissions` |
| **Not one's own role.** A caller who is not an owner edits or deletes no role they hold now, directly or through a group (owner decision of 2026-12-19) | 403 `own_role_edit` |
| **Unique names.** Unique in the organization regardless of case among the roles not deleted. The default rows count, so a custom role cannot be called `admin` or `Owner`; the frontend translates default roles by `key` | 409 `role_name_taken` |
| **A bound.** At most `organizations.custom_roles_max` custom roles that are not deleted (runtime setting, default 50, 1 to 1000) | 409 `custom_role_limit_reached` |
| **A limit fits its holders.** `max_holders` (1 to 10 000) cannot go below the role's active and scheduled user assignments | 409 `holders_exceed_limit` |
| **A limited role stays with users.** `max_holders` cannot be set while a group holds the role, now or later | 409 `role_assigned_to_group` |
| **In use stays.** A role with an active or scheduled assignment, or offered by an open invitation, is not deleted | 409 `role_in_use` |

Details:

- **Edits are a PATCH.** A field left out stays; `description` and `max_holders` may be set to `null` (no description, no limit); `name` and `permissions` may not. `permissions` replaces the whole ticked list. An edit that changes nothing writes nothing.
- **Deleting** is a soft delete (`deleted_at`): the role disappears from the lists, its name is free again, and its history stays. It needs no reason (a `DELETE` has no body).
- **Serialisation.** Creating, editing and deleting lock the organization row first, then the role row (`FOR UPDATE`), so an edit cannot race an assignment that checks what the role holds, and the custom-role bound is exact. Creating an invitation takes no organization lock (`invitations` comes first in the lock order); it takes a share lock on the role after the invitation rows, so a delete at the same moment either waits and then sees the invitation (`role_in_use`), or comes first, and the invitation answers 404 `role_not_found`.
- **History.** Every change writes a row to `org_role_changes`: `action` (`created`, `updated`, `deleted`), `changed_by`, `diff` (`{field: [old, new]}` for `name`, `description`, `max_holders`, and the lists `permissions_added` and `permissions_removed`) and the optional `reason` of the request. `app_rw` may only insert and read the table. `GET /orgs/{org_id}/roles/{role_id}/changes` lists it, newest first; a deleted role keeps its history, and a default role's is empty.
- **Audit.** Each change also writes `role_created`, `role_updated` or `role_deleted` with ids and permission names only; names, descriptions and the reason stay in the tables.

### Holder limits

A role with `max_holders` counts the user assignments of the role that are not revoked and whose ranges overlap the new one. It counts ranges, not instants: with a limit of 1 and a holder until the end of May, a second holder can be scheduled from June but not from mid-May. The count runs under a row lock on the role, taken after the organization row (lock order in [authentication.md](authentication.md#serialisation)), so two assignments at the same moment cannot both take the last place. Assigning, accepting an invitation and the transfer check it; a full role answers 409 `role_limit_reached`, and an invitation that would overfill it stays open.

### Previewing an edit

`POST /orgs/{org_id}/roles/{role_id}/preview` takes a proposed `permissions` list and answers, for each member who holds the role now (directly or through a group), what they would gain and lose. A holder whose other roles already give a permission gains or loses nothing for it, so both lists can be empty. The list is paged over the holders (cursor pagination, newest membership first). Nothing is written, so the route carries no idempotency key; it has a rate limit (60 a minute a user).

### Stored names the registry no longer knows

When the API starts, the router's lifespan reads the distinct ticked names of every organization and logs the warning `organizations.unknown_permissions` with `names` and `count` if any is not a declared organization permission. Row-level security hides other organizations' rows from `app_rw`, so the read goes through the database function `org_role_permission_names()`: `SECURITY DEFINER`, owned by `app_owner`, a fixed `search_path`, `EXECUTE` for `app_rw` only, and it returns names and nothing else. A failed report logs `organizations.unknown_permissions_failed` and does not stop the start. The worker does not report.

### Renaming a permission

A module that renames a permission it declares ships an Alembic revision that renames it in the stored roles too. `crud.rename_permission_statements(old, new)` builds the two statements: it deletes the old row of a role that ticks both names, then renames the rest.

```python
from alembic import op

from app.modules.organizations.crud import rename_permission_statements


def upgrade() -> None:
    for statement in rename_permission_statements("photos:photo.edit", "photos:photo.update"):
        op.execute(statement)


def downgrade() -> None:
    for statement in rename_permission_statements("photos:photo.update", "photos:photo.edit"):
        op.execute(statement)
```

The statements are plain SQL, so the revision does not depend on how the model looks later. Alembic connects as the owner, which bypasses row-level security, so every organization's roles are renamed. The rename writes no `org_role_changes` row: the role holds the same permission under its new name. The downgrade is not exact when a role ticked both names before the upgrade.

## Transferring a role

`POST /orgs/{org_id}/roles/{role_id}/transfer` with `from_user_id`, `to_user_id`, an optional `at` and an optional `reason` hands a role over: it ends the giver's assignment at `at` (empty or past: now) and starts the receiver's at the same instant, in one transaction. The receiver keeps the role until the giver's assignment would have ended. Code: `service/transfer.py`.

Who may (owner decision of 2026-12-19):

- **The holder** hands over their own assignment. This is the one exception to "nobody changes their own assignments", and it needs no `organizations:role.assign`.
- **Anyone else** needs `organizations:role.assign` and the rules of assigning: only an owner hands over `owner` (403 `owner_only`), a caller who is not an owner hands over only roles within their permissions (403 `role_exceeds_own_permissions`), and the caller is not the receiver (403 `own_role_assignment`).

`require_org_permission` cannot say "the holder or a manager", so the route lists its own dependency `check_transfer` (`dependencies.py`) where the permission would stand: after the rate limit, before `Idempotent`. A retry with the same `Idempotency-Key` is checked again before it is replayed, so a manager who lost `role.assign` meanwhile gets 403 `permission_denied`.

| Rule | Refusal |
|---|---|
| Giver and receiver differ | 400 `invalid_transfer` |
| The caller is the giver or holds `role.assign` | 403 `permission_denied` |
| The giver holds the role directly in an assignment that covers the transfer's instant | 409 `not_role_holder` |
| The receiver is an active member and does not hold the role in the range | 409 `not_a_member`, `role_assignment_overlap` |
| The role's holder limit | 409 `role_limit_reached` |
| A transfer of `owner` leaves an open-ended owner now. A scheduled transfer of the only owner is therefore refused: until the instant the giver's assignment has an end and the receiver's has not started | 409 `last_owner` |

Details:

- The giver's range ends at the instant, so the two ranges do not overlap and the holder count never rises. A giver whose assignment starts exactly at the instant has it cancelled instead (revoke columns set, reason as given), because an empty range would be no assignment.
- The giver's row is shortened, not revoked: its status is `active` until the instant, `ended` after it. The receiver's row has `granted_by` (the caller) and `grant_reason` (the request's reason).
- The answer is `{ended, started}`: both assignments as `RoleAssignmentResponse`.
- Audit: `role_transferred` for the giver and `role_assigned` for the receiver.
- Group assignments are not transferred; revoke and assign instead.

## Groups

A group collects members of the organization; a role assigned to the group reaches each member while both the assignment and the member's place in the group are active, and while the member's membership of the organization is active. Code: `service/groups.py`, `service/group_members.py`. Decisions: [ADR 0023](adr/0023-organizations-roles-groups-and-resource-access.md#groups).

| Rule | Refusal |
|---|---|
| **Unique names.** Unique in the organization regardless of case among the groups not deleted | 409 `group_name_taken` |
| **A bound.** At most `organizations.groups_max` groups that are not deleted (runtime setting, default 100, 1 to 10 000) | 409 `group_limit_reached` |
| **Members are members.** Only an active member of the organization joins a group | 409 `not_a_member` |
| **No overlap.** A user is in the same group at most once for any instant | 409 `group_member_overlap` |
| **Not oneself.** Nobody adds themselves to a group or removes themselves from one | 403 `own_group_membership` |
| **No escalation.** A caller who is not an owner adds, removes and deletes only where the group's roles (active and scheduled) hold nothing they lack | 403 `group_exceeds_own_permissions` |
| The group exists and is not deleted; the user is an active or scheduled member of it | 404 `group_not_found`, `group_member_not_found` |

Details:

- **Group rows are history.** A member's place has a `valid` range, `added_by` and the removal columns; removing ends the range at now (a scheduled place never starts) and sets `removed_at`, `removed_by` and, when the system removed it, `remove_reason` (`membership_ended`, `group_deleted`). In a response, `status` is `revoked` once removed.
- **Deleting a group** is a soft delete that, in the same transaction, ends its members' places (`group_deleted`) and revokes its open role assignments (revoke reason `group_deleted`, one `role_revoked` event each).
- **Roles for groups** go through `POST /orgs/{org_id}/role-assignments` with `group_id` instead of `user_id` (exactly one of them). Never the `owner` role (owner decision of 2026-12-19: owners stay single users, so the last-owner rule is unchanged), never a role with a holder limit, and never to a group the caller is an active or scheduled member of (that would change their own roles). Revoking works for both principals; a group's assignment is revoked by someone who is not in the group.
- **What a member sees.** `GET /orgs/{org_id}/members` and `members/me/permissions` show `roles`, the roles held now directly or through a group, and `groups`, the member's active groups.
- **Serialisation.** Every group write locks the organization row first: adding or removing a member changes what the member holds, which other rules (removal, assignment) compare.

## Explaining a permission

`GET /orgs/{org_id}/members/{user_id}/permissions/explain?permission=...` needs `organizations:role.read` and answers whether an active member holds a permission now, with every source: `role` (a role assigned to the member), `group_role` (a role of one of the member's groups, with `group_id`) or `ownership` (the owner role, which holds everything). `via` lists the role's own permissions that give it: the permission itself, or one that implies it (the full permission for its `.own` variant). For a default role these are the declarations that name the role; for a custom role its ticked names. 400 `unknown_permission` for a name that is no organization permission; 404 `member_not_found` for a user who is no active member. Code: `service/explain.py`.

## Invitations

An administrator invites an email address into the organization with one role; the invited person accepts after signing in. Form: explanation (flow, rules) and reference (table, routes). The decisions are in [ADR 0023 → Amendments 2026-12-13](adr/0023-organizations-roles-groups-and-resource-access.md#amendments-2026-12-13). Code: `service/invitations.py`, `service/invitation_mail.py`, `service/cleanup.py`, `tasks.py`.

**An invitation never creates an account or a session.** Signing in and registering stay in `auth`, unchanged. New and existing accounts use the same flow.

### Flow

1. An administrator calls `POST /orgs/{org_id}/invitations` with `{email, role_id}`. The answer is 201. The request writes the row and an outbox message with the invitation's id.
2. The worker mails a link `{FRONTEND_URL}{FRONTEND_INVITATION_PATH}?token=…` ([README → Configuration](../README.md#configuration)).
3. The frontend keeps the token and calls the public `POST /invitations/lookup`. The answer shows the organization, the role, the inviter and the invited address.
4. The person signs in or registers through the normal auth routes.
5. The frontend calls `POST /invitations/accept` with `{token}` and the bearer token. This creates the membership and the role assignment.

The in-app path needs no token: `GET /invitations` lists the open invitations to the caller's verified address, and `POST /invitations/{id}/accept` or `/decline` answers one. The routes sit in this module, not under `/auth`: `auth` sits left of `organizations` in the import order, and the code follows the URL ([ADR 0032](adr/0032-code-follows-the-url-split.md)). The frontend side of the contract: [backend-contract.md → task 1](../../frontend/documentation/backend-contract.md#backend-task-1-invitation-endpoints-new).

### The table

`invitations` ([database.md](database.md#schema-organizations-module-organizations) has the columns):

- The address is stored lower case, as `users.email` is, so the comparison with an account's address is an equality.
- Only the SHA-256 hash of the token is stored (`token_hash`). The hash written at creation belongs to a value nobody has; the worker replaces it per mail ([Token and mail](#token-and-mail)).
- `end_reason` is `accepted`, `declined`, `revoked` or `superseded`; `ended_at`, `ended_by` and `accepted_user_id` say when and by whom. Expiry is not an `end_reason`: a row is expired when `expires_at` has passed. A response shows one `status`: `pending`, `expired`, `accepted`, `declined`, `revoked` or `superseded`.
- A partial unique index on (`org_id`, `email`) where `ended_at` is null allows one invitation per address and organization that has not ended.
- There is no row-level security ([Which tables are isolated](#which-tables-are-isolated)).

**Lock order.** `invitations` comes right after `idempotency_keys`: `idempotency_keys` → `invitations` → `email_tokens` → `login_challenges` → `users` → ... → `organizations` → `memberships` → `org_roles` → `org_role_assignments` ([authentication.md → Serialisation](authentication.md#serialisation)). Accepting by token locks the invitation, then (to verify the address) the email tokens and the user, then the organization. Creating an invitation takes no organization lock: the limit is a bound, not an invariant.

### Rules

A refusal is an `AppError` with a stable `code`.

| Rule | Refusal |
|---|---|
| **One role, never owner.** An owner gives the `owner` role by assignment after the person has joined | 400 `owner_not_invitable` |
| **No escalation at creation.** A caller who is not an owner invites only with a role whose permissions they hold themselves (the check of role assignment) | 403 `role_exceeds_own_permissions` |
| **The role exists** in this organization | 404 `role_not_found` |
| **One open invitation per address.** A new invitation ends the one that has not ended (an expired one too) as `superseded`; its link answers `invitation_invalid`. Two requests at the same moment: the unique index lets one win | 409 `invitation_conflict` |
| **A limit of open invitations** per organization: those that have neither ended nor expired | 409 `invitation_limit_reached` |
| **Strict address binding.** Only the account whose address equals the invitation's accepts | 409 `invitation_email_mismatch` |
| **Not a member yet.** The invitation stays open | 409 `already_member` |
| **The token proves the mailbox.** Accepting by token verifies a matching, unverified address. The id path and `GET /invitations` need an address that is verified already | 403 `email_not_verified` |
| **Usable.** Unknown, revoked or superseded: `invitation_invalid`. Accepted or declined: `invitation_used`. Past `expires_at`: `invitation_expired` | 400 |

Details:

- **Runtime settings** of the module ([runtime-config.md](runtime-config.md)): `organizations.invitation_days` (default 7, 1 to 30) sets the lifetime of a new invitation; `organizations.open_invitations_max` (default 100, 1 to 10 000) is the limit. A changed lifetime does not change invitations that exist.
- **No enumeration.** Creating an invitation looks at neither accounts nor memberships, so the answer is the same whether the address has an account or is a member already. An unknown token answers like a revoked one.
- **The id path hides other people's invitations.** An invitation addressed to someone else, or one that has ended, answers 404 `invitation_not_found`, like an unknown id. An expired one that nobody ended answers 400 `invitation_expired`.
- **Revoking** ends an invitation that has not ended, an expired one included, as `revoked`. An organization sees only its own invitations: a foreign id is 404 `invitation_not_found`.
- **Clocks.** Expiry and the membership's start use the database clock (`database_now`), as the role rules do.
- **Concurrent accepts.** The row lock makes the second accept see the ended invitation (`invitation_used`), so one membership results.

### Accepting

One transaction (`accept_invitation_by_token`, `accept_invitation`):

1. Lock the invitation (`FOR UPDATE`): by the token's hash, or by id and the caller's address.
2. Refuse an invitation that is not usable, and (token path) an address that differs.
3. Token path only: `users.verify_email_by_invitation` closes the open verification links, locks the user and sets `is_email_verified`, only when the account's address is still the invitation's. It does not commit.
4. Bind the session to the organization, lock the organization row (`FOR NO KEY UPDATE`), refuse an active member (`already_member`) and read the role again.
5. Insert the membership (open-ended, from now) and the role assignment (`granted_by` is the inviter, no reason). End the invitation as `accepted` and write the audit event. One commit. The answer is the organization as `GET /orgs` shows it (`id`, `name`, `joined_at`, `member_until`).

Declining ends the invitation as `declined` for the caller's verified address, with its own audit event.

### Token and mail

The task `organizations.send_invitation` is subscribed to the outbox topic `organizations.invitation_created`, which the request publishes before its commit ([outbox.md](outbox.md)). Its argument is the invitation's id. The token is created in the worker, so it never passes through the outbox or Redis ([ADR 0010](adr/0010-token-emails-rekeyed-in-the-worker.md)):

1. A redelivered message is skipped (`already_processed`, then `record_delivery` after a success).
2. In one transaction under the row lock, the worker skips an invitation that has ended or expired (`email.not_sent`, `reason` `not_open`), creates the token, stores its hash and commits.
3. It renders `templates/invitation.html` (organization, inviter, role, link, expiry in UTC) and sends it with the module's template directory.
4. A failure raises `mail_delivery_error(exc) from None`; the task has `retry_on_error`, so a transient one runs again. Each run re-keys the token: only the link of the latest mail works. Without a configured mailer the task logs `email.not_sent` and sends nothing.

Logs and task arguments never hold the address. A refused lookup or accept logs `organizations.invitation_refused` with `reason` and `path`; an unknown token has no organization to audit.

### Cleanup

The daily task `organizations.cleanup_invitations` (03:30 UTC) deletes invitations that ended or expired more than 30 days ago, whichever came first. The address belongs to someone who may never sign up, so it is kept no longer than needed (GDPR data minimisation). Accepted invitations go too: the membership and the assignment are the lasting record. Batches of 1000, one transaction each, `FOR UPDATE SKIP LOCKED`, at most 100 batches a run, as `users.cleanup` works ([redis.md](redis.md)). The log event `organizations.invitations_cleaned` carries `deleted` and `capped`. `app_rw` keeps `DELETE` on `invitations` for this.

### Invitation routes

Rate limits are per policy name; the policy is counted before any lookup, so a 429 tells no more than the normal answer ([ADR 0013](adr/0013-rate-limiting-in-the-app-on-redis.md)). Every bearer route can also answer 401 `unauthorized`, 403 `password_change_required` and 422; the writes carry `Idempotent` and the list routes cursor pagination.

| Route | Needs | Does |
|---|---|---|
| `POST /orgs/{org_id}/invitations` | `organizations:member.invite`; 20 an hour a user, 100 a day an organization (`organizations.invite.org`) | `{email, role_id}`. 201 `InvitationResponse`. Publishes the mail message. 400 `owner_not_invitable`; 403 `permission_denied`, `role_exceeds_own_permissions`; 404 `role_not_found`; 409 `invitation_limit_reached`, `invitation_conflict`; 429. A role with a holder limit can be offered; accepting checks the limit |
| `GET /orgs/{org_id}/invitations` | `organizations:member.invite` | the organization's invitations, newest first. Open ones by default; `include_closed=true` adds ended and expired ones. Each: `id`, `email`, `role_id`, `status`, `invited_by`, `created_at`, `expires_at`, `ended_at`, `ended_by` |
| `POST /orgs/{org_id}/invitations/{invitation_id}/revoke` | `organizations:member.invite`; 30 a minute a user | ends it as `revoked`. 200 with the invitation. 404 `invitation_not_found` (unknown, another organization's, or ended already); 429 |
| `POST /invitations/lookup` | public; 30 a minute a client address, 10 a minute a token | `{token}` (1 to 256 characters). 200 `InvitationDetailsResponse`: `id`, `email`, `organization {id, name}`, `role {id, key, name}`, `invited_by {username, display_name}` or `null`, `expires_at`. 400 `invitation_invalid`, `invitation_expired`, `invitation_used`; 429. The token travels in the body so it stays out of logs; the answer is `no-store` |
| `POST /invitations/accept` | signed in; 30 a minute a client address, 10 a minute a user | `{token}`. 200 `MyOrganizationResponse`. 400 as for the lookup; 409 `invitation_email_mismatch`, `already_member`, `role_limit_reached` (the invitation stays open); 429 |
| `GET /invitations` | signed in, verified address | the open invitations to the caller's address, newest first, in the shape of the lookup. 403 `email_not_verified` |
| `POST /invitations/{invitation_id}/accept` | signed in; 30 a minute a user (shared with decline) | 200 `MyOrganizationResponse`. 400 `invitation_expired`; 403 `email_not_verified`; 404 `invitation_not_found`; 409 `already_member`, `role_limit_reached`; 429 |
| `POST /invitations/{invitation_id}/decline` | the same | 204. 400 `invitation_expired`; 403 `email_not_verified`; 404 `invitation_not_found`; 429 |

`role.key` in the details is `null` for a custom role. The routes under `/invitations` carry the OpenAPI tag `invitations`.

## Routes

All routes sit under `<API_PREFIX>/orgs` (`/api/v1/orgs`), except the invitation routes under `/invitations`, which [Invitations](#invitation-routes) lists. All are in the OpenAPI document. Every route that has `{org_id}` answers 404 `organization_not_found` to a non-member, and every bearer route can answer 401 `unauthorized` and 403 `password_change_required`; the table lists the other codes. Writes carry a rate limit and `Idempotent`.

| Route | Needs | Does |
|---|---|---|
| `GET /orgs` | signed in | the caller's active memberships, newest first, cursor pagination: `id`, `name`, `joined_at`, `member_until`. No roles |
| `POST /orgs` | signed in; 10 an hour a user | founds an organization with its four default roles; the caller becomes member and owner. 201. 429 |
| `GET /orgs/{org_id}` | member | the organization |
| `PATCH /orgs/{org_id}` | `organizations:organization.update` | renames it. 403 `permission_denied`, 429 |
| `GET /orgs/{org_id}/members` | `organizations:member.read` | active members with username, display name, `roles` (held now, directly or through a group) and `groups` (active), newest first, cursor pagination |
| `DELETE /orgs/{org_id}/members/{user_id}` | `organizations:member.remove` | ends the membership and revokes the roles. 204. 403 `own_role_assignment`, `owner_only`, `member_exceeds_own_permissions`; 404 `member_not_found`; 409 `last_owner`; 429 |
| `POST /orgs/{org_id}/members/me/leave` | member | the same for the caller. 204. 409 `last_owner`; 429 |
| `GET /orgs/{org_id}/members/me/permissions` | member | `roles` (ids, held now, directly or through a group), `groups` (the caller's active groups) and `permissions` (every organization permission held, implications and `.own` variants included). The frontend shows only what these allow |
| `GET /orgs/{org_id}/members/{user_id}/permissions/explain` | `organizations:role.read` | `?permission=` (1 to 128 characters). Where the member's permission comes from ([Explaining a permission](#explaining-a-permission)). 400 `unknown_permission`; 404 `member_not_found` |
| `GET /orgs/{org_id}/roles` | `organizations:role.read` | the organization's roles with every permission each holds: `id`, `key`, `name`, `description`, `builtin`, `max_holders`, `permissions`, `ticked_permissions` (`null` for default roles) |
| `GET /orgs/{org_id}/roles/{role_id}/changes` | `organizations:role.read` | the role's history, newest first, cursor pagination: `id`, `action` (`created`, `updated`, `deleted`), `changed_by`, `diff`, `reason`, `created_at`. Deleted roles keep theirs; default roles have none. 404 `role_not_found` if the organization never had the role |
| `POST /orgs/{org_id}/roles` | `organizations:role.manage`; 30 a minute a user (shared by the three role writes) | creates a custom role: `name`, optional `description`, `max_holders`, `permissions`, `reason`. 201 `RoleResponse`. 400 `unknown_permission`; 403 `role_exceeds_own_permissions`; 409 `role_name_taken`, `custom_role_limit_reached`; 429 |
| `PATCH /orgs/{org_id}/roles/{role_id}` | `organizations:role.manage` | changes `name`, `description`, `max_holders` or the full `permissions` list, with an optional `reason`. 200 `RoleResponse`. 400 `unknown_permission`; 403 `builtin_role_immutable`, `own_role_edit`, `role_exceeds_own_permissions`; 404 `role_not_found`; 409 `role_name_taken`, `holders_exceed_limit`, `role_assigned_to_group`; 429 |
| `DELETE /orgs/{org_id}/roles/{role_id}` | `organizations:role.manage` | soft deletes a custom role. 204. 403 `builtin_role_immutable`, `own_role_edit`, `role_exceeds_own_permissions`; 404 `role_not_found`; 409 `role_in_use`; 429 |
| `POST /orgs/{org_id}/roles/{role_id}/preview` | `organizations:role.manage`; 60 a minute a user | `{permissions}`. Per current holder `user_id`, `username`, `display_name`, `gained`, `lost`; cursor pagination; no idempotency key ([Previewing an edit](#previewing-an-edit)). 400 `unknown_permission`; 403 `builtin_role_immutable`; 404 `role_not_found`; 429 |
| `POST /orgs/{org_id}/roles/{role_id}/transfer` | the giver, or `organizations:role.assign`; 30 a minute a user (shared with assigning) | `from_user_id`, `to_user_id`, optional `at`, `reason`. 200 `{ended, started}` ([Transferring a role](#transferring-a-role)). 400 `invalid_transfer`; 403 `permission_denied`, `own_role_assignment`, `owner_only`, `role_exceeds_own_permissions`; 404 `role_not_found`; 409 `not_role_holder`, `not_a_member`, `role_assignment_overlap`, `role_limit_reached`, `last_owner`; 429 |
| `GET /orgs/{org_id}/role-assignments` | `organizations:role.read` | assignments to members and groups, newest first, cursor pagination. Filters `user_id` (a member's own assignments), `group_id`, `role_id`; `include_closed=true` adds revoked and ended ones, which is the history |
| `POST /orgs/{org_id}/role-assignments` | `organizations:role.assign` | gives a member (`user_id`) or a group (`group_id`) a role: exactly one of them, `role_id`, optional `starts_at`, `ends_at`, `reason` (at most 500 characters). 201. 400 `invalid_validity_range`, `owner_not_assignable_to_group`; 403 `own_role_assignment`, `owner_only`, `role_exceeds_own_permissions`; 404 `role_not_found`, `group_not_found`; 409 `not_a_member`, `role_assignment_overlap`, `role_limit_reached`, `role_has_holder_limit`; 429 |
| `POST /orgs/{org_id}/role-assignments/{assignment_id}/revoke` | `organizations:role.assign` | ends or cancels an assignment of a member or a group, optional `reason`. 200 with the assignment. 403 `own_role_assignment`, `owner_only`, `role_exceeds_own_permissions`; 404 `role_assignment_not_found`; 409 `last_owner`; 429 |
| `GET /orgs/{org_id}/groups` | `organizations:group.read` | the groups, newest first, cursor pagination: `id`, `name`, `description`, `created_at`, `updated_at` |
| `POST /orgs/{org_id}/groups` | `organizations:group.manage`; 30 a minute a user (shared by the group writes) | `name`, optional `description`. 201 `GroupResponse`. 409 `group_name_taken`, `group_limit_reached`; 429 |
| `PATCH /orgs/{org_id}/groups/{group_id}` | `organizations:group.manage` | changes `name` or `description` (`null` removes it). 200. 404 `group_not_found`; 409 `group_name_taken`; 429 |
| `DELETE /orgs/{org_id}/groups/{group_id}` | `organizations:group.manage` | soft deletes the group, ends its members' places and revokes its roles. 204. 403 `group_exceeds_own_permissions`; 404 `group_not_found`; 429 |
| `GET /orgs/{org_id}/groups/{group_id}/members` | `organizations:group.read` | the group's member rows, newest first, cursor pagination; `include_closed=true` adds removed and ended ones. 404 `group_not_found` |
| `POST /orgs/{org_id}/groups/{group_id}/members` | `organizations:group.manage` | `user_id`, optional `starts_at`, `ends_at`. 201 `GroupMemberResponse`. 400 `invalid_validity_range`; 403 `own_group_membership`, `group_exceeds_own_permissions`; 404 `group_not_found`; 409 `not_a_member`, `group_member_overlap`; 429 |
| `DELETE /orgs/{org_id}/groups/{group_id}/members/{user_id}` | `organizations:group.manage` | ends the user's place in the group now. 204. 403 `own_group_membership`, `group_exceeds_own_permissions`; 404 `group_not_found`, `group_member_not_found`; 429 |
| `GET /orgs/{org_id}/permissions/catalogue` | `organizations:role.read` | the organization permissions of the switched-on modules, grouped by module and resource, with `description`, `implies`, `own`, `sensitive` and the default roles that hold each, for the role matrix. The path is spelled `catalogue`, like the platform catalogue ([permissions.md](permissions.md#declaring-permissions)) |

The three routes under `/orgs/{org_id}/invitations` and the five under `/invitations` are in [Invitations → Invitation routes](#invitation-routes).

An assignment in a response shows `principal_type` (`user` or `group`), `user_id` or `group_id` (the other is `null`), `status` (`scheduled`, `active`, `ended`, `revoked`), `starts_at`, `ends_at`, `granted_by`, `grant_reason`, `created_at` and the revoke columns. The module adds read-only sqladmin views of organizations and memberships. The role and group tables have no view, because the admin session is not bound to an organization.

## The admin lookup

The module's admin router is mounted by `create_app()` under `<API_PREFIX>/admin/organizations`, outside the OpenAPI document, behind the admin access token ([ADR 0021](adr/0021-admin-session-audience-and-step-up.md)). It lets an admin find any organization, member or not, for example for the organization filter of the audit search.

| Route | Needs | Does |
|---|---|---|
| `GET /admin/organizations` | `organizations:organization.read` (platform: `admin`, `support`) | every organization, newest first unless `sort` says otherwise, cursor pagination: `{items, next_cursor, total}` (`CountedPage`), each item `{id, name, created_at, updated_at}`. `q` (1 to 100 characters) is a case-insensitive part of the name, `%` and `_` taken literally; `sort` takes up to 3 keys over `name` (without case) and `created_at`; `limit` 1 to 200 (default 20) |
| `GET /admin/organizations/{org_id}` | the same | the same item. 404 `organization_not_found` |

Both share a rate limit of 300 a minute per admin (`organizations.admin_read.user`), because the filter searches as the admin types. Only `organizations` is read: it is the cross-organization index and has no row-level security, so the routes need no binding. An organization has no slug, and the item carries no member count: counting the active memberships of every organization on a page would cost more than the page. `q` is a sequential scan, like the admin's user search.

## What comes later

| Item | What |
|---|---|
| Not planned yet | a reason on deleting a role (a `DELETE` has no body) |
| M1.3 | step-up for `sensitive` permissions, impersonation |
| M1.4 | organization deletion, with the account's grace period; account deletion keeps assignment rows |
| M1.6 | resource grants, `authorize` and `visible_to` ([ADR 0023](adr/0023-organizations-roles-groups-and-resource-access.md#resource-access)) |


## Related

- [ADR 0023](adr/0023-organizations-roles-groups-and-resource-access.md), [ADR 0022](adr/0022-permissions-platform-roles-and-declared-permissions.md)
- [permissions.md](permissions.md): declarations, platform roles
- [database.md → Row-level security](database.md#row-level-security)
- [modules.md](modules.md), [module-features.md](module-features.md)
- [roadmap.md → M1.2](roadmap.md#m12-organizations)
