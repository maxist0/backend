---
status: accepted
date: 2026-12-19
decision-makers: project owner
---

# Organizations: memberships, several roles per member, groups, custom roles with limits, resource access

Builds on [ADR 0022](0022-permissions-platform-roles-and-declared-permissions.md) (declared permissions, fixed role sets). Roadmap items M1.2 and M1.6. Proposed on 2026-12-11, accepted on 2026-12-19 when the last slice of M1.2 was built; the amendments below win over the main text where both speak. Resource access (M1.6) is not built yet.

## Context and Problem Statement

Users found organizations, invite others, create roles and assign them. The roadmap of 2026-12-10 decided that organizations are optional (a user is in none, one or many) and live in the shared schema with `org_id` and row-level security. The owner added on 2026-12-11:

* A member can hold **several roles**. Roles are given to single users **and to groups**.
* Default roles (`owner`, `admin`, `member`, `guest`) are the same everywhere and not editable; organizations create their own roles.
* A role can be limited to a number of holders (for example one); then the holder must hand it over.
* Assignments can be time-limited ("member for one year") and can start in the future; reasons are optional; the history stays readable, and after an account deletion it keeps the anonymised account.
* Permissions on single objects: a member who may only upload may still delete the photos they uploaded; an album can be visible only to group B. Owners see restricted objects.

## Decision Drivers

* One model for everything an organization grants: roles to users and groups, and grants on objects.
* List queries stay one SQL statement ("albums this user may see"), no per-row check.
* No escalation: nobody grants more than they hold.
* The organization can never be left without an owner.
* PostgreSQL only ([ADR 0022](0022-permissions-platform-roles-and-declared-permissions.md)).

## Considered Options

* One role per membership, stored on the membership.
* Role assignments as their own rows, to users and groups, with validity ranges.
* For objects: per-object access lists only, without a restricted mode.
* For objects: grants that extend the organization's roles, plus a per-object restricted mode.

## Decision Outcome

Chosen options: "role assignments as their own rows" and "grants plus a restricted mode", because several roles per member and roles for groups are owner requirements, and the restricted mode is what makes "only group B sees this album" possible without a deny rule.

### Organizations and memberships

* Tables `organizations`, `memberships` (organization, user, `valid` as `tstzrange` with an optional end, joined at), `invitations`. Signing up without an organization is the default.
* A membership grants nothing by itself; it says the user belongs to the organization. Its end ends every right in the organization.
* Organization routes live under `/orgs/{org_id}/...`. Organization tables carry `org_id` and a row-level security policy on `current_setting('app.org_id')`, set with `SET LOCAL` per transaction (works with pgBouncer in transaction mode).
* A caller without an active membership gets 404 for the organization, not 403, so the organization's existence is not revealed. A member without the permission gets 403.

### Roles

* Table `org_roles`: id, organization, `builtin_key` (`owner`, `admin`, `member`, `guest` or empty), name, description, `max_holders` (empty is unlimited), deleted at. Creating an organization creates its four default rows. Default rows are immutable; their permissions come from code ([ADR 0022](0022-permissions-platform-roles-and-declared-permissions.md#fixed-role-sets)), so every assignment points to a row of one table.
* Custom roles: `org_role_permissions` (role, permission name) holds only ticked organization-scope permissions; the closure from `implies` and `own` is applied when resolving. Names are unique per organization, case-insensitive. Deleting a custom role is a soft delete and is refused while it has active or scheduled assignments.
* Every change to a custom role (permissions, name, limit) writes a row to `org_role_changes` (role, actor, diff, reason, at) and an audit event.

### Role assignments

* Table `org_role_assignments`: id, organization, role, principal type (`user` or `group`), principal id, `valid` (`tstzrange`, start now by default or in the future, end optional), granted by, grant reason, revoked at, revoked by, revoke reason.
* A user's effective permissions in an organization are the closure of the union of every active assignment to the user and to every group the user is an active member of, while the membership is active.
* Rows are never deleted; revoking ends the range and fills the revoke columns. The rows are kept as long as the organization exists; account deletion (M1.4) leaves them pointing to the anonymised account.

### Groups

* Tables `org_groups` (organization, name, description) and `org_group_members` (group, user, `valid`, added by, removed at, removed by). A group member must be a member of the organization.
* Groups receive role assignments and resource grants. Group membership rows are history like assignments.

### Rules

* **No escalation.** A caller may assign, edit or grant only roles and levels whose permission closure is a subset of their own effective permissions. Owners are exempt. Nobody changes their own assignments.
* **Sensitive permissions.** Assigning a role or editing a custom role that holds a `sensitive` permission requires holding it and a step-up.
* **Owners.** Only an owner assigns or revokes the owner role. At least one owner assignment to a **user** without an end must exist at all times; the last one cannot be revoked, ended or left.
* **Holder limit.** `max_holders` counts assignments whose ranges overlap the new one, checked under a row lock on the role in the assigning transaction; a full role answers 409 `role_limit_reached`. A role with a limit cannot be assigned to a group, because group changes would change the count. Default roles have no limit.
* **Transfer.** `POST /orgs/{org_id}/roles/{role_id}/transfer` with from, to and an optional time ends the giver's assignment and starts the receiver's in one transaction, now or at the given time.
* **Bounds.** Custom roles, groups and grants per organization are bounded by runtime settings.

### Checking and caching

* `require_org_permission("photos:photo.upload")` is a route dependency of the `organizations` module: resolves the organization from the path, requires an active membership, deny by default, listed before `Idempotent`. `create_app()` refuses a route that names a platform permission here.
* The effective set per (user, organization) is cached in Redis under a key carrying the organization's version (incremented by role edits) and the user's version (incremented by membership, group and assignment changes); the entry expires at the next validity boundary.
* `GET /orgs/{org_id}/members/me/permissions` returns the caller's effective set for the frontend.
* `GET /orgs/{org_id}/members/{user_id}/permissions/explain?permission=...` returns where a permission comes from: a role directly, a role through a group, the `own` variant, a resource grant, or ownership of the organization.
* A role edit can be previewed: which members gain or lose which permission.

### Catalogue for the role matrix

`GET /orgs/{org_id}/permissions/catalog` returns the organization-scope permissions of the enabled modules, grouped by module and resource, with `implies`, `own`, `sensitive` and the default roles' columns. The frontend renders default roles read-only and custom roles editable, and ticks implied permissions automatically.

### Resource access

Built in roadmap item M1.6, tested with a test module; the first real consumer is the first module that needs it.

* A module declares resource types: `ResourceType(name="photos:album", parent="organization", levels={"view": (...), "contribute": (...), "manage": (...)})`. A parent is the organization or another resource type of the same module. A level is an ordered bundle of the module's own organization permissions; the registry validates it.
* A resource table carries `org_id`, the ids of its resource ancestors (`album_id` on a photo), an optional owner column and `restricted` (boolean, default false).
* Table `resource_grants`: organization, resource type, resource id, principal type (`user`, `group` or `role`), principal id, level, `valid`, granted by, grant reason, revoked columns. Row-level security as for every organization table.
* A permission P on resource R is granted when one of these holds:
  1. Neither R nor an ancestor is restricted, and the caller's organization permissions contain P.
  2. The caller holds `P.own` and owns R.
  3. An active grant on R or an ancestor, to the caller, one of the caller's groups or one of the caller's roles, has a level containing P. Grants extend the organization roles: a guest given `contribute` on one album can upload there.
  4. The caller holds the owner role of the organization (owner decision: owners see restricted objects).
* `authorize(...)` checks one object; the module passes the loaded resource's ids, ancestors and owner, so the permissions code never reads module tables. `visible_to(stmt, ...)` adds the same rule to a list query as one `EXISTS` over `resource_grants` (index on type and id), with the caller's roles and groups as parameters from the cache.
* A module that deletes a resource revokes its grants in the same transaction; a registry test checks every module that declares resource types.
* Not built: deny rules, roles inheriting roles, field-level permissions, sharing across organizations.

### Consequences

* Good, because one table shape (assignment with principal, range, reasons, revoke columns) serves roles, groups and grants, and it is the history.
* Good, because "only group B sees this album" and "members delete their own photos" need no code beyond declarations and the module's owner column.
* Good, because list queries stay one statement.
* Bad, because a resource table must carry its ancestors' ids; moving a photo to another album updates the photo row.
* Bad, because several roles, groups and grants make a decision harder to follow; the explain endpoint is therefore part of the scope, not an extra.
* Bad, because organization owners always see restricted objects; a "private even from the owner" mode would be a new decision.

## Pros and Cons of the Options

### One role per membership

* Good, because simplest matrix and check.
* Bad, because the owner requires several roles per member and roles for groups.

### Separate role assignments

* Good, because several roles, groups, time ranges and history fall out of one row shape.
* Bad, because the escalation and limit rules must reason over unions.

### Per-object access lists only

* Good, because explicit.
* Bad, because every object would need a list; objects without one would be unreachable or open, which needs a default rule anyway.

### Grants plus restricted mode

* Good, because objects follow the organization's roles by default and only special ones carry grants.
* Bad, because the rule has four branches to test.

## More Information

Platform side and declarations: [ADR 0022](0022-permissions-platform-roles-and-declared-permissions.md). Roadmap items M1.2, M1.6. Frontend invitation contract: [backend-contract.md task 1](../../../frontend/documentation/backend-contract.md#backend-task-1-invitation-endpoints-new). The implementation of M1.2 is described in [organizations.md](../organizations.md).

## Amendments 2026-12-12

Decisions of the owner while building M1.2 slice 1. They amend the sections above; where both speak, this list wins. The status stays proposed until the last slice is built.

### Slices

* **M1.2 is built in slices, each reviewed before the next.** Slice 1: organizations, memberships, the four default roles, role assignments to users, the owner rules, `require_org_permission`, row-level security, `members/me/permissions` and the catalogue. Slice 2: invitations. Slice 3: custom roles (changes, holder limits, the role-edit preview, the transfer endpoint, the report of stored permission names and the rename helper). Slice 4: groups, with the explain endpoint.
* **Organization deletion moves to M1.4**, with the account's grace period. It leaves M1.2.

### Row-level security

* **Only tables inside one organization are isolated.** Today `org_roles` and `org_role_assignments`; the tables of later modules that hold an organization's data will be. This amends "Organization tables carry `org_id` and a row-level security policy": `organizations` and `memberships` have no policy. They are the index for lookups across organizations, and every query on them filters by the user or the organization explicitly.
* The binding is `bind_org(db, org_id)` in the core; the session class re-applies it in every transaction of the session. `OrgMember` calls it for a route. See [database.md](../database.md#row-level-security).
* `GET /orgs` lists the caller's memberships without roles, because row-level security hides the assignments of other organizations by design. A client reads the roles of one organization from `members/me/permissions`.

### Checking: no cache

* **There is no permission cache.** The second bullet of "Checking and caching" (the versioned Redis cache per user and organization) is dropped, and so are the cache parameters of `visible_to` in "Resource access": platform and organization permissions are resolved from PostgreSQL on each check, and the result is reused for the whole request through FastAPI's per-request dependency cache. The time is measured by the histogram `authz_resolve_seconds{scope}`. A cache is introduced only when the metric shows a need (README known issue 44).
* Reasons: the answer is always correct inside the transaction that uses it; time boundaries are exact; there is no invalidation path that could leave a revoked permission alive; there is no Redis special case. The cost is one indexed query per protected request.
* `sensitive` permissions need a step-up only from M1.3. `organizations:member.remove` and `organizations:role.assign` are sensitive in the catalogue until then.

### Routes

* **Invitations live under `/invitations/lookup` and `/invitations/accept`** in the module `organizations` (slice 2), not under `/auth/invitations/`. `auth` sits left of `organizations` in the import order, and the code follows the URL ([ADR 0032](0032-code-follows-the-url-split.md)). The frontend changes two URLs. What accept does changed on 2026-12-13 (see the amendments below).
* The catalogue route is `GET /orgs/{org_id}/permissions/catalogue`, spelled like the platform catalogue (the text above said `catalog`).
* The module has a kill switch; it is not `can_disable=False`.

## Amendments 2026-12-13

Decisions of the owner while building M1.2 slice 2 (invitations). They amend the sections above and the amendments of 2026-12-12; where they speak, this list wins. The status stays proposed until the last slice is built. The implementation is described in [organizations.md → Invitations](../organizations.md#invitations).

### Invitations create no account

* **An invitation never creates an account or a session.** This replaces the account-creating accept of the frontend's first proposal (backend task 1: username and password in the accept call, a `LoginResponse` back). Signing in and registering stay entirely in `auth`; the frontend keeps the link's token and accepts after the sign-in. Reason: one place creates accounts and sessions, with its rate limits, lockout and MFA; an invitation that created a session would bypass them.
* **The flow is the same for a new and an existing account.** The mail link is `{FRONTEND_URL}{FRONTEND_INVITATION_PATH}?token=…`. The frontend calls the public `POST /invitations/lookup`, the person signs in or registers, and the frontend calls `POST /invitations/accept` with `{token}` and the bearer token.
* **An in-app path exists too.** `GET /invitations` lists the open invitations to the caller's *verified* address; `POST /invitations/{id}/accept` and `/decline` answer one without a token. Reason: a person who lost the mail, or whose token a page reload dropped, still finds the invitation.

### Binding to the address

* **Strict binding.** Only the account whose address equals the invitation's (stored lower case) accepts: 409 `invitation_email_mismatch`. Reason: an invitation grants a role, so it must not work for whoever holds the link.
* **Accepting by token verifies an unverified matching address.** The token proves control of the mailbox, as a verification link does. The module `users` provides the building block (`verify_email_by_invitation`: no commit, the audit event `users.email_verified` with `reason: invitation`), because only `users` writes `is_email_verified`.
* **The id path needs a verified address** (403 `email_not_verified`): without a token nothing else proves the mailbox.

### What an invitation holds

* **One role per invitation, never `owner`** (400 `owner_not_invitable`). An owner gives the role by assignment after the person has joined. **No escalation at creation:** a caller who is not an owner invites only with a role whose permissions they hold.
* **New permission** `organizations:member.invite`: held by `admin`, implies `member.read` and `role.read`, not sensitive.
* **One unended invitation per address and organization.** A new one ends the old as `superseded`. The number of open invitations per organization and the lifetime are runtime settings of the module (`organizations.open_invitations_max`, default 100; `organizations.invitation_days`, default 7).
* **The token is hashed at rest and created in the worker**, as in [ADR 0010](0010-token-emails-rekeyed-in-the-worker.md): the mail task re-keys it per mail, so it never passes through the outbox or Redis, and only the latest mail's link works.

### Tables

* **`invitations` has no row-level security.** It is an index table like `memberships`: the lookup by token and `GET /invitations` read across organizations, and every query filters by organization, token hash, or address and id. This follows the rule of the 2026-12-12 amendment.
* **Lock order.** `invitations` comes right after `idempotency_keys`: `idempotency_keys` → `invitations` → `email_tokens` → `login_challenges` → `users` → ... → `organizations` → `memberships` → `org_roles` → `org_role_assignments`. Accepting by token locks the invitation first, then verifies the address, then locks the organization.
* **Old rows are deleted.** A daily task deletes invitations 30 days after they ended or expired, and `app_rw` keeps `DELETE` on the table. Reason: the address may belong to someone who never signs up, and GDPR data minimisation asks to keep it no longer than needed. This differs from `memberships` and assignments, which are history.

### Slice 1 rule changed: removing a member

* **Removing a member follows the no-escalation rule.** Only an owner removes an owner (403 `owner_only`, checked explicitly: `admin` and `owner` hold the same permissions today). Otherwise the target's effective permissions must be a subset of the caller's, owners exempt (403 `member_exceeds_own_permissions`). This amends the slice 1 text that removal had no check beyond the owner rule.
* **Guests keep 403 on the catalogue and the member list.** Confirmed; no change.

## Amendments 2026-12-19

Decisions of the owner while building M1.2 slices 3 (custom roles) and 4 (groups), and what was settled while building them. They amend the sections above and the earlier amendments; where they speak, this list wins. With them the ADR is accepted. The implementation is described in [organizations.md → Custom roles](../organizations.md#custom-roles), [→ Transferring a role](../organizations.md#transferring-a-role) and [→ Groups](../organizations.md#groups).

### Owner decisions

* **Transfer.** The caller of `POST /orgs/{org_id}/roles/{role_id}/transfer` is either the current holder handing over their own assignment, an explicit exception to "nobody changes their own assignments" that needs no `organizations:role.assign`, or holds `organizations:role.assign` and passes the rules of assigning (only owners hand over `owner`, no escalation, not their own assignment as giver or receiver). The route checks this with a dependency of its own before `Idempotent`, so a replay is authorised too.
* **No edit of one's own role.** A caller who is not an owner may not edit or delete a custom role they hold themselves, directly or through a group: 403 `own_role_edit`. Owners are exempt.
* **Owners are users.** The `owner` role is never assigned to a group: 400 `owner_not_assignable_to_group`. The last-owner rule is unchanged.

### Custom roles

* **Names.** Unique per organization regardless of case among the roles not deleted, the four default rows included: a custom role cannot be called `admin` (409 `role_name_taken`). One partial unique index on (`org_id`, `lower(name)`) covers both.
* **What is stored and resolved.** `org_role_permissions` holds the ticked names only. A custom role holds the union of the registry's closures of the ticked names it still declares as organization permissions; unknown names are ignored (fail closed). Submitted names must be declared organization permissions, `.own` variants included: 400 `unknown_permission`, with the names listed.
* **No escalation, both ways.** For a caller who is not an owner, both what the role holds now and what it would hold after the edit must be within their permissions; the same for creating and deleting.
* **New permission** `organizations:role.manage`: held by `admin`, implies `role.read`, sensitive.
* **History.** `org_role_changes` gets the columns of the main text plus `action` (`created`, `updated`, `deleted`); `app_rw` may only insert and read it. Audit events carry ids and permission names, never the reason or a name. Deleting has no reason, because a `DELETE` carries no body. `GET /orgs/{org_id}/roles/{role_id}/changes` (needs `role.read`) lists the history, newest first; a deleted role keeps it.
* **Ticked list in the answer.** `RoleResponse` carries `ticked_permissions` beside `permissions`: the stored names without implications, which a client edits and sends back, so a later change of a module's `implies` keeps reaching the role. Names no module declares any more are left out, and the field is `null` for default roles.
* **Bound.** Runtime setting `organizations.custom_roles_max`, default 50, 1 to 1000.
* **Holder limit.** Counted over the user assignments that are not revoked and overlap the new range, under a row lock on the role taken after the organization row; also when an invitation is accepted (it stays open when the role is full). `max_holders` cannot be lowered below the active and scheduled user holders (409 `holders_exceed_limit`), nor set while a group holds the role (409 `role_assigned_to_group`).
* **Stale names.** At API startup the module's router lifespan reads the distinct stored names across organizations through the `SECURITY DEFINER` function `org_role_permission_names()` (owner `app_owner`, fixed `search_path`, `EXECUTE` for `app_rw` only), because row-level security hides them from `app_rw`, and logs the unknown ones. No core change was needed. `crud.rename_permission_statements(old, new)` gives an Alembic revision the statements that rename a permission in every stored role.
* **Transfer details.** The receiver's assignment runs from the transfer to the end the giver's had; the giver's is shortened, not revoked. A scheduled transfer of the only owner is refused (409 `last_owner`), because until then no open-ended owner would remain.

### Groups

* **Permissions.** `organizations:group.read` (`admin`, `member`) and `organizations:group.manage` (`admin`, sensitive, implies `group.read`).
* **Resolution.** A member's roles are their direct assignments and the assignments to every group they are an active member of, while the group is not deleted and their membership of the organization is active: one query. `MemberResponse.roles` and `members/me/permissions` show these effective roles and add the active group ids.
* **Rules.** A group member is an active member of the organization (409 `not_a_member`). Adding or removing one needs `group.manage`, and for a caller who is not an owner the group's roles (active and scheduled) must be within their permissions (403 `group_exceeds_own_permissions`); nobody adds or removes themselves (403 `own_group_membership`). Assigning or revoking a role of a group the caller is an active or scheduled member of counts as changing one's own assignments (403 `own_role_assignment`). A role with a holder limit is never assigned to a group (409 `role_has_holder_limit`).
* **Endings.** Deleting a group is a soft delete that ends its member rows and revokes its open role assignments in the same transaction (reason `group_deleted`). Ending a membership ends the user's open group memberships (reason `membership_ended`). Member removal compares the effective permissions, groups included.
* **Bound.** Runtime setting `organizations.groups_max`, default 100, 1 to 10 000.
* **Explain.** `GET /orgs/{org_id}/members/{user_id}/permissions/explain?permission=` (needs `role.read`) lists each source: a role directly, a role through a group, or ownership, with the role's own permissions that imply it. Resource grants join it with M1.6.

### Lock order

`organizations` → `memberships` → `org_roles` → `org_role_permissions` → `org_role_changes` → `org_groups` → `org_group_members` → `org_role_assignments` ([authentication.md → Serialisation](../authentication.md#serialisation)). Every write of the module locks the organization row first, except creating an invitation (`invitations` precedes `organizations`): it takes a share lock on the role after the invitation rows, so a concurrent delete of the role either sees the invitation or makes the creation answer 404 `role_not_found`.
