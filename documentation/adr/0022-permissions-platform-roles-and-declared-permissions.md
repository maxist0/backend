---
status: accepted
date: 2026-12-12
decision-makers: project owner
---

# Permissions in PostgreSQL: fixed role sets, permissions declared by modules, platform roles

Settles open decision D3 in detail and amends [ADR 0020](0020-module-contract-v2.md) (`Permission` gains fields). The organization side follows in [ADR 0023](0023-organizations-roles-groups-and-resource-access.md). Roadmap items M1.1 and, for impersonation, M1.3. Accepted on 2026-12-12 with the build of M1.1. Where the build differs from the text below, [Amendments 2026-12-12](#amendments-2026-12-12) and [Amendment 2026-12-20](#amendment-2026-12-20-superadmin-only-through-the-cli) win.

## Context and Problem Statement

The roadmap rewrite of 2026-12-10 decided D3 as "dual-scope RBAC in the database, permissions declared by modules, none in the JWT". Before M1.1 started, the owner refined the requirements on 2026-12-11:

* Two separate worlds. The **platform** is the operator's staff working in the admin frontend (tickets, errors, scaling). **Organizations** are the customers: users found organizations, invite others, create their own roles and assign them. A route needs a permission that is fixed in code (`photos:upload`).
* Platform staff hold no organization permission. A user's permissions in organization 1 say nothing about organization 2.
* Platform roles are fixed: `superadmin`, `admin`, `support`. Organization default roles are fixed: `owner`, `admin`, `member`, `guest`; organizations add their own roles ([ADR 0023](0023-organizations-roles-groups-and-resource-access.md)).
* **A module adds permissions, never roles.** The registry must know every permission at startup and hand the catalogue to the frontend for a role matrix.
* Some permissions imply others (`photo.edit` implies `photo.view`), and the backend enforces it.
* Role assignments can be time-limited and can start in the future; every assignment and revocation takes an optional reason; the history of who held which role stays readable.
* Platform roles require two-factor authentication.
* For support, a platform admin impersonates a user for a short time, logged.

How are permissions declared, stored, resolved and checked so that all of this holds, a change takes effect on the next request, and no service is added to the single server?

## Decision Drivers

* PostgreSQL only: no authorization service, no policy language, no external package. Owner decision of 2026-12-11.
* Permissions are never in a token; a change takes effect on the next request, a scheduled one at its start time.
* A new module changes only its own package: no migration, no seed for its permissions.
* Deny by default; a mistake in a declaration stops the startup instead of granting silently.
* The frontend can show the same hierarchy and defaults the backend enforces.
* The history of assignments is queryable data, not only audit events.

## Considered Options

* Casbin (`pycasbin` with the async SQLAlchemy adapter).
* A Zanzibar-style service (OpenFGA, SpiceDB).
* A policy decision point (Cerbos, OPA).
* Own tables in PostgreSQL, permissions and role sets declared in code.

## Decision Outcome

Chosen option: "own tables in PostgreSQL, permissions and role sets declared in code", because it needs no service and no dual write, keeps the check and the data in one transaction, and lets the registry validate every declaration at startup. Research of 2026-12-11 (sources under More Information): the open-source Oso library was archived on 2026-10-22; OpenFGA and SpiceDB are maintained but run as a service each, which turns every role change into a write to two stores; Cerbos stores no relationships; Casbin's async adapter declares Python up to 3.12 and filters no lists in SQL.

### Declaring permissions

`Permission` in `app.core.contract` gains fields:

```python
Permission(
    name="photos:photo.delete",          # <module>:<resource>.<action>
    scope="organization",                # "platform" or "organization"
    description="Delete photos",
    implies=("photos:photo.view",),      # same module, same scope
    own=True,                            # adds "photos:photo.delete.own"
    sensitive=False,                     # warn and require step-up when granted
    default_roles=("admin",),            # default roles that hold it
    default_roles_own=("member",),       # default roles that hold only the .own variant
)
```

* **Grouping** follows the name: module, then resource, then action. There is no separate group object.
* **`implies`** points only to permissions of the same module and scope. The registry rejects unknown names and cycles and computes the transitive closure once. Roles store only the permissions someone ticked; the closure is applied when permissions are resolved, so a changed hierarchy in code applies to every role without a data migration.
* **`own`** (organization scope only) declares a second grantable permission `<name>.own`: the same action, limited to objects whose owner is the caller. `<name>` implies `<name>.own`. The module defines ownership and passes the owner to the check ([ADR 0023](0023-organizations-roles-groups-and-resource-access.md#resource-access)).
* **`sensitive`** marks permissions such as deleting an organization or managing roles. Granting a role that holds one requires holding it oneself and a recent second factor (step-up, M1.3).
* **`default_roles`** and **`default_roles_own`** name roles of the permission's scope only; an unknown or wrong-scope role stops the startup. `superadmin` and `owner` hold every permission of their scope, including those of modules added later, and are never named.

### Fixed role sets

* Platform: `superadmin`, `admin`, `support`. Organization defaults: `owner`, `admin`, `member`, `guest`.
* The sets are constants of the core. A module cannot declare a role. What a default role holds is the union of the declarations that name it, so it is defined entirely in code and is the same in every deployment and every organization. Default roles are not editable.
* Platform roles have no custom variant. Custom roles exist only inside an organization ([ADR 0023](0023-organizations-roles-groups-and-resource-access.md)).

### Platform role assignments

Table `platform_role_assignments`: id, user, role, `valid` (`tstzrange`), granted by, grant reason, revoked at, revoked by, revoke reason, created at.

* A user can hold several platform roles; the effective platform permissions are the closure of their union.
* `valid` starts now by default or at a future time; its end is optional. An assignment is active while `valid @> now()` and it is not revoked; the check evaluates this on every resolution, so a start or an end takes effect to the second without a job.
* Rows are never deleted. Revoking sets the revoke columns and ends the range. The table is the history; changes also write audit events (`permissions.platform_role_granted`, `permissions.platform_role_revoked`). Account deletion (M1.4) keeps the rows, which then point to the anonymised account.
* An assignment requires an active second factor on the account; a holder cannot switch the second factor off. Platform permissions are honoured only in an admin session whose token's `amr` shows a second factor. This needs TOTP before any platform role is assigned, so TOTP moves to roadmap item M1.0.
* The CLI (`superadmin set`, M1.5) and a superadmin with step-up assign platform roles. Since [Amendment 2026-12-20](#amendment-2026-12-20-superadmin-only-through-the-cli), `superadmin` itself only through the CLI.

### Separation of platform and organizations

* A platform permission is checked only on admin routes, with the admin token. An organization permission is resolved only from the caller's memberships in the organization named by the route.
* No platform role implies an organization permission. Platform staff see an organization's data only by impersonating a member.

### Impersonation (built with M1.3 and M2.6)

* `superadmin` and `admin` may impersonate with the user's full rights; `support` read-only. Read-only is enforced centrally: every method but `GET` and `HEAD` answers 403. This relies on the existing rule that `GET` has no side effect.
* The target must not hold a platform role. A reason is required, the session is short-lived and needs step-up, and the token carries an `act` claim (RFC 8693) naming the admin.
* Every request in the session writes an audit event naming the admin and the user. The user is not notified (owner decision).
* Changing the password, the email or the second factor, API keys, account deletion and granting roles are refused in any impersonated session.

### Checking

* `require_platform_permission("jobs:dead_letter.retry")` is a route dependency: deny by default, listed before `Idempotent`. `create_app()` refuses to start if a route names an undeclared permission or one of the other scope.
* Resolution reads a per-user permission set from Redis. The key carries a per-user version that every assignment change increments in the same transaction. The entry expires at the user's next validity boundary (the earliest future start or end), so scheduled changes need no invalidation. Without Redis the set is computed from PostgreSQL.
* A permission name stored in the database that the registry no longer knows (a removed module, a renamed permission) is ignored and reported at startup. A migration helper renames a permission in stored roles.
* A refused check counts in the metric `authz_denied_total{permission}`; it writes no audit event.

### Catalogue

The registry offers the catalogue per scope: permissions grouped by module and resource, with description, `implies`, `own`, `sensitive` and the default-role matrix, restricted to modules whose kill switch is on. The admin API serves the platform catalogue; the organization catalogue is in [ADR 0023](0023-organizations-roles-groups-and-resource-access.md). Permission and role names are stable keys the frontend translates; `description` is the English fallback.

### Consequences

* Good, because adding a module with permissions changes only its package: defaults come from its declarations, the matrix from the registry.
* Good, because a check and the data it protects live in one PostgreSQL transaction, and scheduled grants work without a job.
* Good, because a wrong declaration (unknown role, cycle, wrong scope) stops the startup instead of granting.
* Good, because platform staff cannot reach tenant data except through an audited impersonation.
* Bad, because an organization cannot change what a default role holds; it must create a custom role.
* Bad, because relationship-heavy cases beyond [ADR 0023](0023-organizations-roles-groups-and-resource-access.md)'s resource grants (deep graphs, cross-organization sharing) would need new tables or a new decision.
* Neutral, because TOTP moves ahead of the permissions work.

## Pros and Cons of the Options

### Casbin

* Good, because embedded, maintained, models RBAC with domains.
* Bad, because policies are strings in its own table, beside the module declarations; the async adapter declares Python up to 3.12; no list filtering in SQL; multi-process cache reload needs a watcher.

### Zanzibar-style service (OpenFGA, SpiceDB)

* Good, because relationship graphs of any depth, list queries, maintained (Apache-2.0).
* Bad, because one more service on the single server, and every grant becomes a write to two stores. OpenFGA documents no consistency token, so "effective on the next request" would not hold. List queries return capped id lists instead of an SQL filter.

### Policy decision point (Cerbos, OPA)

* Good, because conditions and query plans translatable to SQL.
* Bad, because a service, a policy language beside Python, and no storage of relationships; the role assignments would still live in PostgreSQL.

### Own tables in PostgreSQL

* Good, because no service, one transaction, startup validation, list filtering as SQL.
* Bad, because the check, the cache and the rules for escalation are ours to build and test.

## More Information

Organizations, custom roles, groups and resource access: [ADR 0023](0023-organizations-roles-groups-and-resource-access.md). Roadmap items M1.0, M1.1, M1.3. The implementation is described in [permissions.md](../permissions.md).

Sources, accessed 2026-12-11: [osohq/oso](https://github.com/osohq/oso) (archived), [OpenFGA consistency](https://openfga.dev/docs/interacting/consistency), [SpiceDB consistency](https://authzed.com/docs/spicedb/concepts/consistency), [Cerbos query plan adapter for SQLAlchemy](https://docs.cerbos.dev/cerbos/latest/recipes/query-plan-adapters/sqlalchemy), [casbin-async-sqlalchemy-adapter](https://pypi.org/project/casbin-async-sqlalchemy-adapter/), [PostHog access control](https://posthog.com/docs/settings/access-control), [Cal.com access control](https://cal.com/docs/api-reference/v2/access-control).

## Amendments 2026-12-12

Decisions of the owner while building M1.1. They amend the sections above; where both speak, this list wins.

### Placement

* **The platform-role primitive is core.** `app.core.permissions` holds the table `platform_role_assignments`, the resolution, grant, revoke and revoke-all, and the audit events. The role sets are in `app.core.contract.roles`. Reason: `users` and `auth` sit left of `permissions` in the import order ([ADR 0019](0019-default-module-set-and-layers.md)) but need the check and the rule that a holder keeps the second factor.
* **`require_platform_permission(name)`** lives in `app.modules.users`, beside `Idempotent`, because it needs `CurrentUser`.
* The module `permissions` adds only the admin API, the catalogue, the sqladmin view and the `superadmin` command.

### Resolution and the check

* **No Redis permission cache in M1.1.** Platform permissions are resolved from PostgreSQL on each check: one indexed query, with the closure precomputed in the registry. The versioned cache comes with M1.2 for organization permissions. This replaces the second bullet of "Checking" above.
* **The cache is dropped (owner decision of 2026-12-12, built with M1.2).** Neither platform nor organization permissions are cached: both are resolved from PostgreSQL on each check, and the result is reused for the whole request. The histogram `authz_resolve_seconds{scope}` measures the resolution, and a cache is introduced only when it shows a need. This supersedes the previous bullet and the second bullet of "Checking" above. Reasons and the organization side: [ADR 0023](0023-organizations-roles-groups-and-resource-access.md#checking-no-cache).
* **Stored permission names move to M1.2.** "A permission name stored in the database that the registry no longer knows is ignored and reported at startup" and the rename helper are not built: platform assignments store role names, a fixed enum, so nothing stored can go stale before organization roles store permission names.
* The permission check answers `permission_denied` before `mfa_required`, so a user without the permission learns nothing from the answer.

### Admin routes

* The admin routes are built but unreachable: they sit behind `admin_access`, which answers 404 until the admin session exists (M2.6). The check uses the normal access token and requires `mfa` in `amr`. Step-up for `sensitive` permissions comes with M1.3. `python -m app.cli superadmin set|unset <email>` is the working path until M2.6.

### Assignments and the second factor

* **An admin's MFA removal revokes all the user's platform roles** in the same transaction (reason `mfa_removed_by_admin`). Self-removal of the last second factor is refused with 409 `platform_role_requires_mfa` while the user holds a role, now or scheduled.
* A past `starts_at` is clamped to now. Revoking a scheduled assignment keeps its range; revoking an active one ends it at now.
* The table has no foreign key to `users`, following `runtime_flag_overrides`: the core does not depend on a module's table.
* Free-text reasons stay in the table and never enter audit details.

### Names

* The audit events are `core.platform_role_granted` and `core.platform_role_revoked`, not `permissions.*`, because the core writes them.
* The CLI (`superadmin set`, pulled forward from M1.5) also has `superadmin unset`.

## Amendment 2026-12-20: superadmin only through the CLI

Owner decision: the `superadmin` role is granted and revoked only with `python -m app.cli superadmin set|unset <email>`, never through the admin API. The CLI is the permanent path for this role, not a stopgap until the admin pages.

* Why: an account that reaches a superadmin's admin session (a stolen session, a hijacked browser) cannot use it to make itself or an accomplice superadmin, nor to lock out the other superadmins by revoking their role. Changing the role needs shell access to the deployment, which is a separate and audited barrier.
* `POST /admin/permissions/assignments` accepts only `admin` and `support`; `superadmin` is a 422 `validation_error` at `role`, before any lookup.
* `POST /admin/permissions/assignments/{assignment_id}/revoke` answers 403 `superadmin_cli_only` for a `superadmin` assignment and changes nothing. The check reads the assignment's role before the lock (a row's role never changes), so it comes after the 404 of an unknown id and before `own_platform_role` and the 404 of a closed row. The caller holds `permissions:platform_role.assign`, which implies reading every assignment, so the order reveals nothing new.
* The listing, the role resolution and the check are unchanged: superadmin assignments are still listed with their history.
