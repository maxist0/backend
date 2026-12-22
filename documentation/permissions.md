# Permissions and platform roles

How a module declares permissions, how platform roles are assigned and how a route checks one. Form: explanation and reference, with how-to sections for declaring and checking. The decision is [ADR 0022](adr/0022-permissions-platform-roles-and-declared-permissions.md); the table is in [database.md](database.md#schema-platform_role_assignments-core). Roadmap item M1.1.

This page covers the declarations and the platform side. The organization side (memberships, the default roles in an organization, `require_org_permission`) is in [organizations.md](organizations.md) ([ADR 0023](adr/0023-organizations-roles-groups-and-resource-access.md)). The admin routes of this page take an admin access token from the admin sign-in ([authentication.md → Admin session](authentication.md#admin-session), [ADR 0021](adr/0021-admin-session-audience-and-step-up.md)); the [CLI](#the-cli) assigns the first role.

## What there is

| Concept | Meaning |
|---|---|
| Permission | a name `<module>:<resource>.<action>` that a module declares and a route checks. Scope `platform` or `organization` |
| Platform role | one of `superadmin`, `admin`, `support`: the operator's staff, working in the admin frontend |
| Organization role | one of `owner`, `admin`, `member`, `guest`: the defaults of every organization ([organizations.md](organizations.md#default-roles)) |
| Assignment | a user holds a platform role for a time range, with a reason and a history |

A module adds permissions and never roles. The role sets are fixed in the core, so what a default role holds is the union of the declarations that name it and is the same in every deployment. No permission is ever in a token.

## Where the parts live

| Part | Where | Why there |
|---|---|---|
| `Permission`, `RequiredPermission`, the role sets (`PlatformRole`, `OrgRole`, `SCOPE_ROLES`, `ALL_PERMISSIONS_ROLE`) | core, `src/app/core/contract/declarations.py`, `roles.py` | the module contract |
| Validation, closure, the role matrices, `check_route_permissions` | core, `src/app/core/registry.py` | checked once at startup in the API, the worker and the relay |
| Table `platform_role_assignments`, grant, revoke, the resolution, the check, the metric | core, `src/app/core/permissions/` | `users` and `auth` sit left of `permissions` in the import order, but `users` needs the check and the rule that a holder keeps the second factor |
| `require_platform_permission(name)` | `app.modules.users`, `dependencies.py`, beside `AdminIdempotent` | it needs `AdminUser` and the admin token |
| Admin API, catalogue, sqladmin view, rules of who may grant what | module `permissions`, `src/app/modules/permissions/` | the part that is only an API |
| `python -m app.cli superadmin ...` | `src/app/cli/superadmin.py` | the only way to grant and revoke `superadmin` |

## Declaring permissions

A module lists its permissions in `Module(permissions=...)` ([modules.md](modules.md#what-a-module-declares)):

```python
from app.core import Permission

Permission(
    name="photos:photo.delete",           # <module>:<resource>.<action>
    scope="organization",                 # "platform" or "organization"
    description="Delete photos",          # English fallback of the translation
    implies=("photos:photo.view",),       # same module, same scope
    own=True,                             # also declares "photos:photo.delete.own"
    sensitive=False,
    default_roles=("admin",),             # default roles that hold it
    default_roles_own=("member",),        # default roles that hold only the .own variant
)
```

| Field | Meaning |
|---|---|
| `name` | `<module>:<resource>.<action>`; the module prefix is required and the name is used once |
| `scope` | `platform`: granted by a platform role. `organization`: granted by a role inside one organization |
| `description` | shown where roles are edited; the frontend translates the name and shows this text as the fallback |
| `implies` | permissions of the same module and scope that holding this one grants as well |
| `own` | organization scope only. Also declares `<name>.own`, the same action limited to objects the caller owns, and `<name>` implies it. The module defines ownership |
| `sensitive` | a route that checks it needs a step-up: a second factor shown within `STEP_UP_MAX_AGE_MINUTES`, else 403 `step_up_required` ([Checking](#checking)). The rule that granting a role holding it needs holding it oneself is not enforced yet; platform roles are granted with `permissions:platform_role.assign`, which is sensitive itself. The `.own` variant inherits it |
| `default_roles` | default roles of the scope that hold it |
| `default_roles_own` | default roles that hold only the `.own` variant |

`build_registry(MODULES)` refuses every mistake with `RegistryError`, so the API, the worker and the relay do not start:

- a name that is not `<module>:<resource>.<action>`, or a declared name equal to the generated `.own` variant of another;
- `own` on a platform permission, or `default_roles_own` without `own`;
- a role in `default_roles` or `default_roles_own` that is not a role of the permission's scope, or the role that holds everything (`superadmin`, `owner`): those are never named;
- a role in both `default_roles` and `default_roles_own`;
- an `implies` target that is not declared, belongs to another module or has another scope;
- permissions that imply each other in a cycle.

The registry then holds, for every permission, its closure: itself and everything it implies, transitively (`registry.permission_closure`). A role stores nothing; it is computed from the declarations (`registry.platform_role_permissions`, `registry.org_role_permissions`). `superadmin` and `owner` hold every permission of their scope, including those of modules added later. Any other role holds the closure of every permission that names it in `default_roles`, plus the closure of the `.own` variant for `default_roles_own`.

The two permissions of the module `permissions` are the first declarations:

| Permission | Implies | Sensitive | `admin` | `support` | `superadmin` |
|---|---|---|---|---|---|
| `permissions:platform_role.read` | | no | yes | yes | yes |
| `permissions:platform_role.assign` | `permissions:platform_role.read` | yes | no | no | yes |

`GET /api/v1/admin/permissions/catalogue` serves the platform catalogue: the permissions grouped by module and resource, each with `description`, `implies`, `own`, `sensitive` and the default roles that hold it (`roles`, `roles_own`). Modules switched off by their kill switch are left out. The frontend uses it for the role matrix.

## Platform roles

| Role | Holds |
|---|---|
| `superadmin` | every platform permission, those of later modules included |
| `admin` | what the declarations name for `admin` |
| `support` | what the declarations name for `support` |

A user can hold several platform roles; the effective permissions are the union of their closures. Platform roles have no custom variants, and a platform role never implies an organization permission: platform staff reach a tenant's data only by impersonating a member (Roadmap M1.3 and M2.6, [ADR 0022](adr/0022-permissions-platform-roles-and-declared-permissions.md#impersonation-built-with-m13-and-m26)).

### The table

`platform_role_assignments` belongs to the core (`PlatformRoleAssignment`). One row is one role of one user for a time range.

| Column | Meaning |
|---|---|
| `user_id` | the user. No foreign key: the core does not depend on the table of a module, like `runtime_flag_overrides` |
| `role` | `superadmin`, `admin` or `support`, a checked VARCHAR ([ADR 0012](adr/0012-schema-conventions-uuidv7-value-enums-usernames.md)) |
| `valid` | `tstzrange` `[start, end)`; no open start (a CHECK); an open end lasts until revoked |
| `granted_by`, `grant_reason` | who and why; `granted_by` is empty when the CLI granted it |
| `revoked_at`, `revoked_by`, `revoke_reason` | filled when the assignment is revoked |

Rows are never deleted: `app_rw` has no `DELETE` on the table, and revoking sets the revoke columns. The table is the history. An assignment is in one of four states:

| State | Condition |
|---|---|
| `scheduled` | not revoked; `valid` starts in the future |
| `active` | not revoked; `valid` contains now |
| `ended` | not revoked; `valid` ended |
| `revoked` | `revoked_at` is set |

- A start in the past counts as now, so the history never claims a role was held before it was granted. "Now" is the database clock (`database_now`, PostgreSQL's `now()`), the clock every check compares with; the application clock could run ahead and make a fresh grant look scheduled to the next request. An end that is not after the start is refused (400 `invalid_validity_range`).
- Revoking an active assignment ends its range at now. Revoking a scheduled one keeps its range and marks it revoked; it never starts.
- A user cannot hold the same role twice for overlapping ranges (409 `platform_role_overlap`). Different roles may overlap.
- Free-text reasons stay in this table. They are never copied into audit details, because they may name people ([audit.md](audit.md#writing-an-event)).
- Account deletion (Roadmap M1.4) keeps the rows; they then point to the anonymised account.

### Rules for a grant

The service of the module `permissions` (`src/app/modules/permissions/service.py`) applies these before it calls the core's `grant_platform_role`:

| Rule | Refusal |
|---|---|
| The role is `admin` or `support` (the admin API; the CLI grants `superadmin`) | 422 `validation_error` at `role` |
| The caller is not the target | 403 `own_platform_role` |
| The account exists | 404 `user_not_found` |
| The account is active, its email address is verified and it has a confirmed second factor | 409 `platform_role_not_eligible` |
| The end is after the start | 400 `invalid_validity_range` |
| No overlap with the user's open assignment of the same role | 409 `platform_role_overlap` |

Revoking follows the same lock order and refuses a `superadmin` assignment (403 `superadmin_cli_only`; only the CLI revokes it), the caller's own assignment (403 `own_platform_role`) and an assignment that is unknown, already revoked or ended (404 `platform_role_assignment_not_found`).

Grant and revoke take the user's row lock (`SELECT ... FOR NO KEY UPDATE`, `lock_user`) before they touch `platform_role_assignments`, which comes last in the global lock order ([authentication.md → Serialisation](authentication.md#serialisation)). The same lock is held by the removal of a second factor, so a grant and the removal of the user's last factor cannot pass each other.

### Audit events

Each grant and revoke writes an audit event in the caller's transaction ([audit.md](audit.md#core-events)).

| Event | `details` |
|---|---|
| `core.platform_role_granted` | `assignment_id`, `role`, `starts_at`, `ends_at` |
| `core.platform_role_revoked` | `assignment_id`, `role` |

The target is the user. The actor is the admin for the API, `system` for the CLI, and `admin` without a user id for the "Remove MFA" admin panel action.

### The second factor

A platform role needs a second factor, in three places:

- **At assignment.** A user without a confirmed second factor cannot be granted a role (409 `platform_role_not_eligible`).
- **While held.** The user cannot remove the last second factor: `DELETE /users/me/mfa/totp` answers 409 `platform_role_requires_mfa` while the user holds a platform role, now or scheduled. The check runs after the password is confirmed and under the user lock, before the code is checked.
- **In use.** A platform permission counts only in a session whose access token carries `mfa` in `amr` ([authentication.md](authentication.md#the-amr-claim)). The session proves it at sign-in; enabling TOTP does not upgrade a running session.

An admin who removes a user's second factors (the admin panel's "Remove MFA", for a user who lost the app and the codes) revokes all the user's platform roles in the same transaction, with the reason `mfa_removed_by_admin`. The audit event `users.mfa_disabled` gets the count as `revoked_platform_roles`.

## Checking

`require_platform_permission(name)` is a route dependency in `app.modules.users` for admin routes. Deny by default: a route without it is not protected by a permission. List it after the rate limit and before `AdminIdempotent`, so a replay is checked too ([module-features.md](module-features.md#making-a-route-idempotent)):

```python
from app.modules.users import (
    AdminIdempotent,
    AdminUser,
    StepUpRequiredError,
    by_admin_user,
    require_platform_permission,
)

@router.post(
    "/assignments",
    status_code=status.HTTP_201_CREATED,
    summary="Grant a platform role",
    dependencies=[
        rate_limit("permissions.assign.user", "30/minute", key=by_admin_user),
        require_platform_permission("permissions:platform_role.assign"),
        AdminIdempotent,
    ],
    responses=problem_responses(
        Unauthorized, PasswordChangeRequiredError, Forbidden, StepUpRequiredError,
        NotFound, Conflict, 400, 422, RateLimitedError,
    ),
)
async def grant_platform_role(..., current_user: AdminUser) -> ...:
```

Platform permissions belong on a module's admin routes, in the module's `router/` package as `admin_router`, passed as `AdminContribution(router=admin_router)` ([modules.md](modules.md#what-a-module-declares)). `create_app()` mounts it behind `admin_access`, which refuses every token but an admin access token with 401. Admin routes use `AdminUser`, `AdminIdempotent` and `by_admin_user`, never `CurrentUser`, `Idempotent` or `by_user`: those read the public token (`tests/unit/core/test_idempotency.py` checks the marker).

### What the check does

1. `admin_access` and `AdminUser` answer first: 401 `unauthorized` for a missing token, a token of the public API, an admin token without `mfa` in `amr` or an account that may not act, or 403 `password_change_required` during a forced password change.
2. The user's platform roles are read from PostgreSQL (`platform_roles`): not revoked, `valid` contains the database clock's now. One indexed query on `(user_id, id)`.
3. Their permissions are the union of the registry's precomputed closures (`registry.platform_role_permissions`), so no closure is computed per request.
4. A user without the permission gets 403 `permission_denied`.
5. A user with it, in a session without `mfa` in `amr`, gets 403 `mfa_required`. Every admin session has it, so this is a second line behind `AdminUser`.
6. A `sensitive` permission also needs a step-up: `auth_time` of the token older than `STEP_UP_MAX_AGE_MINUTES` (5) gives 403 `step_up_required`. `POST /admin/auth/step-up` renews it ([authentication.md → Step-up](authentication.md#step-up)).

`permission_denied` is checked before `mfa_required` and `step_up_required`, so a user without the permission learns nothing about either. A refusal counts in the metric `authz_denied_total{permission}` ([monitoring.md](monitoring.md#api-metrics)) and writes no audit event.

A start or an end of a time range takes effect on the next request, to the second, without a job: the range is evaluated on every check.

There is no permission cache, and none is planned (owner decision of 2026-12-12). Platform and organization permissions are resolved from PostgreSQL on each check: always correct inside the transaction that uses the answer, exact time boundaries, no invalidation path that could leave a revoked permission alive, no Redis special case. The cost is one indexed query per protected request. The histogram `authz_resolve_seconds{scope}` (`platform`, `organization`) measures the resolution; a cache is introduced only when it shows a need ([README known issue 44](../README.md#known-issues), [ADR 0022](adr/0022-permissions-platform-roles-and-declared-permissions.md#resolution-and-the-check)). A platform check resolves once for each `require_platform_permission` on a route; the organization side resolves once per request however many guards a route lists ([organizations.md](organizations.md#one-resolution-per-request)).

Outside a route, `platform_roles(db, user_id)` and `platform_permissions(db, user_id, registry)` from `app.core` give the current roles and permissions.

### Startup refusal

A route dependency made by `require_platform_permission` carries a `RequiredPermission`. After the routers are mounted, `create_app()` calls `check_route_permissions`, which walks every route's dependencies. The app does not start (`RegistryError`) when a route names a permission no module declares, or checks it in the other scope.

## The admin API

Mounted by `create_app()` under `<API_PREFIX>/admin/permissions`, outside the OpenAPI document, behind `admin_access`. Every route needs an admin access token ([authentication.md → Admin session](authentication.md#admin-session)); the checks are those of [Checking](#checking).

| Route | Permission | Does |
|---|---|---|
| `GET /me` | none beyond the admin session | the caller's active platform roles and every permission they hold, for the admin frontend. A user without a role gets empty lists |
| `GET /catalogue` | `permissions:platform_role.read` | the platform catalogue, see [Declaring permissions](#declaring-permissions) |
| `GET /assignments` | `permissions:platform_role.read` | assignments, newest first, cursor pagination. Filters `user_id`, `role`; `include_closed=true` adds revoked and ended ones, which is the history |
| `GET /assignments/{assignment_id}` | `permissions:platform_role.read` | one assignment in any state, the same item as the list, so an admin page can open one from a link (an audit reference). 404 `platform_role_assignment_not_found` |
| `POST /assignments` | `permissions:platform_role.assign` (sensitive: step-up) | grants a role: `user_id`, `role` (`admin` or `support`; `superadmin` is a 422), optional `starts_at`, `ends_at`, `reason` (at most 500 characters). 201. Rate limit 30 a minute per admin; `AdminIdempotent` |
| `POST /assignments/{assignment_id}/revoke` | `permissions:platform_role.assign` (sensitive: step-up) | ends or cancels an assignment, optional `reason`. 200 with the assignment; 403 `superadmin_cli_only` for a `superadmin` assignment. Same rate limit; `AdminIdempotent` |

A response shows `status` (`scheduled`, `active`, `ended`, `revoked`), `starts_at`, `ends_at`, `granted_by`, `grant_reason`, `created_at` and the revoke columns. It also names the accounts, so an admin page needs no lookup of its own: `user`, `granted_by_user` and `revoked_by_user` are each `{id, username, display_name}`, without the email. `granted_by_user` and `revoked_by_user` are `null` when the command line did it, when nobody revoked yet, or when no account has the id any more (the columns have no foreign key); the id columns stay. The list reads the names of a whole page in one query. The refusals are in [Rules for a grant](#rules-for-a-grant).

`superadmin` is granted and revoked only with [the CLI](#the-cli), never through this API ([ADR 0022 → Amendment 2026-12-20](adr/0022-permissions-platform-roles-and-declared-permissions.md#amendment-2026-12-20-superadmin-only-through-the-cli)): an account that takes over an admin session can neither make a new superadmin nor lock the others out. The grant refuses the role in validation (422 at `role`). A revocation checks the role after the 404 of an unknown id and before `own_platform_role` and the 404 of a closed row; the caller may read every assignment, so the order reveals nothing. The listing still shows superadmin assignments.

`permissions:platform_role.assign` is sensitive, so granting and revoking answer 403 `step_up_required` unless the session showed a second factor within `STEP_UP_MAX_AGE_MINUTES`. The audit events of a grant and a revocation name the admin as the actor.

The module `permissions` has no kill switch (`can_disable=False`): switching it off must not hide who holds which role. It adds a read-only sqladmin view of the table, history columns included, and a sidebar entry that needs `permissions:platform_role.read`. Its public router is empty.

## The admin module

The module `admin` declares two platform permissions for the admin panel itself ([ADR 0021 → Amendment 2026-12-21](adr/0021-admin-session-audience-and-step-up.md#amendment-2026-12-21-manifest)):

| Permission | Implies | Sensitive | `admin` | `support` | `superadmin` | Gates |
|---|---|---|---|---|---|---|
| `admin:dashboard.read` | | no | yes | yes | yes | the sidebar entry `/admin` (the overview) |
| `admin:tool.read` | | no | yes | no | yes | the sidebar entry `/admin/integrations` and `tools` in the manifest |

`GET /api/v1/admin/manifest` (mounted directly under `<API_PREFIX>/admin`, outside the OpenAPI document) needs only the admin session; the permissions filter its content, not the route. It returns the modules that are switched on, the sidebar entries (`AdminContribution.nav`) of those modules whose permission the caller holds, and the tools if the caller holds `admin:tool.read`. A user without a platform role gets 200 with the module list and empty `nav` and `tools`. The permissions are read from PostgreSQL on every request. The module has no kill switch (`can_disable=False`).

## The config module

The module `config` declares two platform permissions for the runtime controls: log levels, kill switches, flags and settings ([runtime-config.md → The admin API](runtime-config.md#the-admin-api)):

| Permission | Implies | Sensitive | `admin` | `support` | `superadmin` | Gates |
|---|---|---|---|---|---|---|
| `config:runtime.read` | | no | yes | yes | yes | the pages `/admin/config/modules` and `/admin/config/flags` and every `GET` of `/admin/config` |
| `config:runtime.manage` | `config:runtime.read` | yes (step-up) | yes | no | yes | every change; each needs a reason |

The module has no kill switch (`can_disable=False`): switching it off would take away the switches themselves.

## The CLI

The command `superadmin` is the only way to grant and revoke the `superadmin` role: the admin API refuses it ([The admin API](#the-admin-api)). It makes the first platform administrator and is the way back in when the last one is gone. It runs as the application role and builds the registry and `Settings` like `flag` and `setting` ([runtime-config.md → The CLI](runtime-config.md#the-cli)), so it reads `.env.local` with `--env dev`. It needs no Redis: roles are resolved from PostgreSQL on every check, so running processes see the change on their next request.

```bash
uv run python -m app.cli --env dev superadmin set user@example.com --reason "first administrator"
uv run python -m app.cli --env dev superadmin unset user@example.com --reason "left the team"
```

| Command | Does |
|---|---|
| `superadmin set <email>` | grants `superadmin` from now on, open-ended. The address is matched in lower case. Refuses an unknown address (`user_not_found`), an account that is inactive, unverified or without a second factor (`platform_role_not_eligible`) and a user who holds `superadmin` already, active or scheduled (`platform_role_overlap`) |
| `superadmin unset <email>` | revokes every active and scheduled `superadmin` assignment of the account; prints how many (0 is not an error). Refuses an unknown address |

`--reason` is stored in the role's history. Each change is audited with the actor `system`. A refusal prints `error: <code>: <detail>` to stderr and exits with 1. The account must have set up an authenticator app and signed in with it to use the role: the CLI grants the role, the session still has to prove `mfa`.

The `--help` output was checked. The commands themselves are untested against a database in this documentation run.

## What comes later

| Item | What |
|---|---|
| M1.2 slices 1 and 2 (built) | organizations, memberships, default roles, invitations, `require_org_permission`, row-level security ([organizations.md](organizations.md)) |
| M1.2 slice 3 | the report of stored permission names the registry no longer knows, and the helper that renames a permission in stored roles. Platform assignments store role names, a fixed set, so there is nothing to report or rename before custom organization roles store permission names |
| M1.3 | impersonation, API-key scopes (the step-up for `sensitive` permissions is built, 2026-12-19) |
| M1.4 | account deletion keeps assignment rows |
| M2.6 | the admin host and ForwardAuth for the tools (the admin session is built, 2026-12-19, and the manifest, 2026-12-21, [ADR 0021](adr/0021-admin-session-audience-and-step-up.md)) |

## Related

- [ADR 0022](adr/0022-permissions-platform-roles-and-declared-permissions.md), [ADR 0023](adr/0023-organizations-roles-groups-and-resource-access.md)
- [organizations.md](organizations.md)
- [modules.md → What a module declares](modules.md#what-a-module-declares)
- [authentication.md → MFA](authentication.md#mfa)
- [audit.md](audit.md)
- [roadmap.md → M1.1](roadmap.md#m11-permissions)
