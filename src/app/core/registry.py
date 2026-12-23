"""The registry: every declaration of every module in `MODULES`, checked once.

`build_registry(MODULES)` runs in each composition root (API, worker, relay,
the `flag` and `setting` commands) at startup; a broken declaration stops
the process there. Rules: documentation/modules.md#what-a-module-declares,
ADR 0020.
"""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType, ModuleType
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.dependencies.models import Dependant
from fastapi.routing import iter_route_contexts
from sqladmin import ModelView
from starlette.routing import BaseRoute
from taskiq import AsyncTaskiqDecoratedTask

from app.core.audit.models import CORE_EVENT_PREFIX, CoreAuditEvent
from app.core.config import Settings
from app.core.contract import (
    ALL_PERMISSIONS_ROLE,
    AUDIT_COLUMNS,
    OWN_SUFFIX,
    SCOPE_ROLES,
    AuditColumn,
    AuditRef,
    EntityKind,
    Flag,
    Module,
    NotificationType,
    OrgRole,
    Permission,
    PermissionScope,
    PlatformRole,
    RequiredPermission,
    RuntimeSetting,
    Subscription,
)
from app.core.tasks import (
    MAX_AGE_LABEL,
    REDELIVERY_IDLE_MS,
    TIMEOUT_LABEL,
    label_seconds,
)

IDEMPOTENCY_RETENTION_HOURS = "core.idempotency_retention_hours"
OUTBOX_RETENTION_HOURS = "core.outbox_retention_hours"
JOB_RUN_RETENTION_DAYS = "core.job_run_retention_days"
DEAD_LETTER_RETENTION_DAYS = "core.dead_letter_retention_days"
TASK_MAX_DELIVERIES = "core.task_max_deliveries"
# The core's own runtime settings, named `core.<setting>`; the module name
# `core` is reserved for them and the core's audit events.
CORE_RUNTIME_SETTINGS = (
    RuntimeSetting(
        name=IDEMPOTENCY_RETENTION_HOURS,
        description="Hours an Idempotency-Key and its stored response are kept, so "
        "a retry within them gets the first answer again. Stored responses can "
        "hold personal data, so the window stays short; the hourly cleanup "
        "deletes older keys.",
        default=24,
        minimum=1,
        maximum=168,
    ),
    RuntimeSetting(
        name=OUTBOX_RETENTION_HOURS,
        description="Hours published outbox messages and inbox entries are kept "
        "before the daily cleanup deletes them. Within this window a "
        "redelivered message is still recognised as processed.",
        default=168,
        minimum=24,
        maximum=8_760,
    ),
    RuntimeSetting(
        name=JOB_RUN_RETENTION_DAYS,
        description="Days the record of a background task run (status, timing, "
        "error type, counts) is kept before the daily cleanup deletes it. The "
        "record holds no task arguments.",
        default=30,
        minimum=1,
        maximum=365,
    ),
    RuntimeSetting(
        name=DEAD_LETTER_RETENTION_DAYS,
        description="Days a dead letter (a task message that failed for good) is "
        "kept, open or resolved, before the daily cleanup deletes it. Dead "
        "letters keep the task arguments, ids that can name users, for the "
        "replay.",
        default=90,
        minimum=7,
        maximum=365,
    ),
    RuntimeSetting(
        name=TASK_MAX_DELIVERIES,
        description="Deliveries of one task message (per attempt) before it is "
        "moved to the dead letters instead of being run again. A worker that "
        "dies on a message gets it again after 10 minutes; this ends such a "
        "crash loop.",
        default=5,
        minimum=2,
        maximum=50,
    ),
)


class RegistryError(RuntimeError):
    """A module declaration breaks a rule of the module contract."""


@dataclass(frozen=True, slots=True)
class Registry:
    """The union of the declarations of every registered module.

    Attributes:
        modules: The modules in `MODULES` order.
        permissions: Permission catalogue by name, the generated `.own`
            variants included.
        permission_closure: Each permission to itself and everything it
            implies, transitively.
        platform_role_permissions: What each platform role holds, closed.
        org_role_permissions: What each default organization role holds,
            closed.
        flags: Feature flags by name, the kill switches included.
        kill_switches: Kill-switch flag name to its module.
        runtime_settings: Runtime settings by name.
        audit_event_types: Every audit event type, `<module>.<value>`, and
            the core's own (`core.<value>`).
        audit_failure_types: The event types the modules mark as failures.
        entities: Entity kinds by name.
        audit_columns: Each `audit_events` column that points at a kind, to
            that kind.
        audit_refs: `(event module, details key)` to the reference; the
            event module is filled in.
        topics: Outbox topic to the module that publishes it.
        subscriptions: Outbox topic to the tasks that run for it.
        notifications: Notification types by name.
        task_modules: Task name to the module that defines the task.
        admin_views: The sqladmin views of every module.
    """

    modules: tuple[Module, ...]
    permissions: Mapping[str, Permission]
    permission_closure: Mapping[str, frozenset[str]]
    platform_role_permissions: Mapping[PlatformRole, frozenset[str]]
    org_role_permissions: Mapping[OrgRole, frozenset[str]]
    flags: Mapping[str, Flag]
    kill_switches: Mapping[str, str]
    runtime_settings: Mapping[str, RuntimeSetting]
    audit_event_types: frozenset[str]
    audit_failure_types: frozenset[str]
    entities: Mapping[str, EntityKind]
    audit_columns: Mapping[AuditColumn, EntityKind]
    audit_refs: Mapping[tuple[str, str], AuditRef]
    topics: Mapping[str, str]
    subscriptions: Mapping[str, tuple[Subscription, ...]]
    notifications: Mapping[str, NotificationType]
    task_modules: Mapping[str, str]
    admin_views: tuple[type[ModelView], ...]


def kill_switch_name(module: str) -> str:
    """The flag that switches `module` off at runtime."""
    return f"module.{module}.enabled"


def build_registry(modules: Iterable[Module]) -> Registry:
    """Check every module's declarations and collect them.

    Args:
        modules: `MODULES`, in dependency order.

    Returns:
        The registry.

    Raises:
        RegistryError: A name is used twice, lacks its module's prefix, or
            a reference points at nothing declared.
    """
    modules = tuple(modules)
    _unique("module", [module.name for module in modules])
    if any(module.name == CORE_EVENT_PREFIX for module in modules):
        raise RegistryError(f"module name {CORE_EVENT_PREFIX!r} is reserved")

    permissions = _with_own_variants(
        _by_name(
            "permission",
            [(m, p.name, p) for m in modules for p in m.permissions],
            separator=":",
        )
    )
    closure = _permission_closure(permissions)
    flags = _by_name("flag", [(m, f.name, f) for m in modules for f in m.flags])
    kill_switches: dict[str, str] = {}
    for module in modules:
        if module.can_disable:
            name = kill_switch_name(module.name)
            if name in flags:
                raise RegistryError(f"flag {name!r} is reserved for the kill switch")
            flags[name] = Flag(
                name=name, description=f"Module {module.name} is on.", default=True
            )
            kill_switches[name] = module.name
    settings = _runtime_settings(modules)
    notifications = _by_name(
        "notification type",
        [(m, n.name, n) for m in modules for n in m.notifications],
    )
    topics = _by_name("topic", [(m, t, m.name) for m in modules for t in m.topics])

    subscriptions: dict[str, tuple[Subscription, ...]] = {}
    for module in modules:
        for subscription in module.subscriptions:
            if subscription.topic not in topics:
                raise RegistryError(
                    f"module {module.name!r} subscribes to the undeclared topic "
                    f"{subscription.topic!r}"
                )
            subscriptions[subscription.topic] = (
                *subscriptions.get(subscription.topic, ()),
                subscription,
            )

    for module in modules:
        _check_admin_contribution(module, permissions)

    entities = _by_name(
        "entity kind", [(m, e.name, e) for m in modules for e in m.entities]
    )

    return Registry(
        modules=modules,
        permissions=MappingProxyType(permissions),
        permission_closure=MappingProxyType(closure),
        platform_role_permissions=MappingProxyType(
            {
                PlatformRole(role): held
                for role, held in _role_permissions(
                    "platform", permissions, closure
                ).items()
            }
        ),
        org_role_permissions=MappingProxyType(
            {
                OrgRole(role): held
                for role, held in _role_permissions(
                    "organization", permissions, closure
                ).items()
            }
        ),
        flags=MappingProxyType(flags),
        kill_switches=MappingProxyType(kill_switches),
        runtime_settings=MappingProxyType(settings),
        audit_event_types=frozenset(
            f"{module.name}.{event.value}"
            for module in modules
            if module.audit_events is not None
            for event in module.audit_events
        )
        | {event.event_type for event in CoreAuditEvent},
        audit_failure_types=_audit_failure_types(modules),
        entities=MappingProxyType(entities),
        audit_columns=MappingProxyType(_audit_columns(entities, permissions)),
        audit_refs=MappingProxyType(_audit_refs(modules, entities)),
        topics=MappingProxyType(topics),
        subscriptions=MappingProxyType(subscriptions),
        notifications=MappingProxyType(notifications),
        task_modules=MappingProxyType(_task_modules(modules)),
        admin_views=tuple(
            view for module in modules if module.admin for view in module.admin.views
        ),
    )


def _unique(kind: str, names: list[str]) -> None:
    seen: set[str] = set()
    for name in names:
        if name in seen:
            raise RegistryError(f"{kind} {name!r} is declared twice")
        seen.add(name)


def _by_name[T](
    kind: str, entries: list[tuple[Module, str, T]], *, separator: str = "."
) -> dict[str, T]:
    """Index declarations by name; each name carries its module's prefix."""
    result: dict[str, T] = {}
    for module, name, value in entries:
        prefix = f"{module.name}{separator}"
        if not name.startswith(prefix) or name == prefix:
            raise RegistryError(
                f"{kind} {name!r} of module {module.name!r} must start with {prefix!r}"
            )
        if name in result:
            raise RegistryError(f"{kind} {name!r} is declared twice")
        result[name] = value
    return result


def _with_own_variants(declared: dict[str, Permission]) -> dict[str, Permission]:
    """Check each declaration's own fields and add the `.own` variants.

    See documentation/permissions.md#declaring-permissions.
    """
    result = dict(declared)
    for permission in declared.values():
        _check_permission_fields(permission)
        if not permission.own:
            continue
        variant = f"{permission.name}{OWN_SUFFIX}"
        if variant in result:
            raise RegistryError(
                f"permission {variant!r} is declared twice (it is the own variant "
                f"of {permission.name!r})"
            )
        result[variant] = Permission(
            name=variant,
            scope=permission.scope,
            description=f"{permission.description} (own only)",
            sensitive=permission.sensitive,
        )
    return result


def _check_permission_fields(permission: Permission) -> None:
    """Name format, `own` scope and default roles of one declaration."""
    name = permission.name
    resource, _, action = name.partition(":")[2].partition(".")
    if not resource or not action:
        raise RegistryError(
            f"permission {name!r} must be named <module>:<resource>.<action>"
        )
    if permission.own and permission.scope != "organization":
        raise RegistryError(
            f"permission {name!r}: only organization permissions have an own variant"
        )
    if permission.default_roles_own and not permission.own:
        raise RegistryError(
            f"permission {name!r} names default_roles_own but has no own variant"
        )
    allowed = SCOPE_ROLES[permission.scope] - {ALL_PERMISSIONS_ROLE[permission.scope]}
    for role in (*permission.default_roles, *permission.default_roles_own):
        if role not in allowed:
            raise RegistryError(
                f"permission {name!r} names the role {role!r}; the {permission.scope} "
                f"roles it may name are {sorted(allowed)}"
            )
    if set(permission.default_roles) & set(permission.default_roles_own):
        raise RegistryError(
            f"permission {name!r} names a role in both default_roles and "
            "default_roles_own"
        )


def _permission_closure(
    permissions: Mapping[str, Permission],
) -> dict[str, frozenset[str]]:
    """Each permission to itself and all it implies; checks every `implies`."""
    implied: dict[str, tuple[str, ...]] = {}
    for name, permission in permissions.items():
        module = name.partition(":")[0]
        for target in permission.implies:
            other = permissions.get(target)
            if other is None:
                raise RegistryError(
                    f"permission {name!r} implies the undeclared {target!r}"
                )
            if target.partition(":")[0] != module or other.scope != permission.scope:
                raise RegistryError(
                    f"permission {name!r} may imply only permissions of its own "
                    f"module and scope, not {target!r}"
                )
        own = (f"{name}{OWN_SUFFIX}",) if permission.own else ()
        implied[name] = (*permission.implies, *own)

    closure: dict[str, frozenset[str]] = {}

    def close(name: str, path: tuple[str, ...]) -> frozenset[str]:
        if name in closure:
            return closure[name]
        if name in path:
            cycle = " -> ".join((*path[path.index(name) :], name))
            raise RegistryError(f"permissions imply each other in a cycle: {cycle}")
        held = {name}
        for target in implied[name]:
            held |= close(target, (*path, name))
        closure[name] = frozenset(held)
        return closure[name]

    for name in permissions:
        close(name, ())
    return closure


def _role_permissions(
    scope: PermissionScope,
    permissions: Mapping[str, Permission],
    closure: Mapping[str, frozenset[str]],
) -> dict[str, frozenset[str]]:
    """What each role of `scope` holds: the declarations naming it, closed."""
    held: dict[str, set[str]] = {role: set() for role in SCOPE_ROLES[scope]}
    for name, permission in permissions.items():
        if permission.scope != scope:
            continue
        held[ALL_PERMISSIONS_ROLE[scope]].add(name)
        for role in permission.default_roles:
            held[role] |= closure[name]
        for role in permission.default_roles_own:
            held[role] |= closure[f"{name}{OWN_SUFFIX}"]
    return {role: frozenset(names) for role, names in held.items()}


def check_route_permissions(routes: Sequence[BaseRoute], registry: Registry) -> None:
    """Refuse routes whose dependencies check an unknown or wrong-scope permission.

    A checking dependency carries `required_permission` (a
    `RequiredPermission`); `create_app()` calls this once the routers are in.

    Raises:
        RegistryError: A route names a permission the registry does not
            know, or checks it in the other scope.
    """
    # `app.routes` keeps included routers as a tree; the contexts are the
    # routes as mounted, with the dependencies of every enclosing router.
    for context in iter_route_contexts(routes):
        dependant: Dependant | None = getattr(context, "dependant", None)
        if dependant is None:
            continue
        for required in _required_permissions(dependant):
            permission = registry.permissions.get(required.name)
            if permission is None:
                raise RegistryError(
                    f"route {context.path!r} checks the undeclared permission "
                    f"{required.name!r}"
                )
            if permission.scope != required.scope:
                raise RegistryError(
                    f"route {context.path!r} checks {required.name!r} in scope "
                    f"{required.scope!r}, but it is declared for {permission.scope!r}"
                )


def _required_permissions(dependant: Dependant) -> list[RequiredPermission]:
    """Every `RequiredPermission` in a route's dependency tree."""
    found: list[RequiredPermission] = []
    for sub in dependant.dependencies:
        required = getattr(sub.call, "required_permission", None)
        if isinstance(required, RequiredPermission):
            found.append(required)
        found += _required_permissions(sub)
    return found


def _audit_failure_types(modules: tuple[Module, ...]) -> frozenset[str]:
    """`<module>.<value>` of every `audit_failures` member; each must be declared."""
    found: set[str] = set()
    for module in modules:
        for event in module.audit_failures:
            members = list(module.audit_events or ())
            # Identity: a member of another enum with an equal value is wrong.
            if not any(event is member for member in members):
                raise RegistryError(
                    f"module {module.name!r} marks {event!r} as a failure, but it "
                    "is not one of its audit_events"
                )
            found.add(f"{module.name}.{event.value}")
    return frozenset(found)


def _audit_columns(
    entities: Mapping[str, EntityKind], permissions: Mapping[str, Permission]
) -> dict[AuditColumn, EntityKind]:
    """Check each kind's read permission and map the columns to their kind."""
    columns: dict[AuditColumn, EntityKind] = {}
    for kind in entities.values():
        permission = permissions.get(kind.read_permission)
        if permission is None or permission.scope != "platform":
            raise RegistryError(
                f"entity kind {kind.name!r} needs a declared platform permission, "
                f"not {kind.read_permission!r}"
            )
        for column in kind.audit_columns:
            if column not in AUDIT_COLUMNS:
                raise RegistryError(
                    f"entity kind {kind.name!r} names the unknown audit column "
                    f"{column!r}; the columns are {list(AUDIT_COLUMNS)}"
                )
            if column in columns:
                raise RegistryError(
                    f"audit column {column!r} is claimed by {columns[column].name!r} "
                    f"and {kind.name!r}"
                )
            columns[column] = kind
    return columns


def _audit_refs(
    modules: tuple[Module, ...], entities: Mapping[str, EntityKind]
) -> dict[tuple[str, str], AuditRef]:
    """Index the audit references by event module and key; check what they name."""
    event_modules = {module.name for module in modules} | {CORE_EVENT_PREFIX}
    refs: dict[tuple[str, str], AuditRef] = {}
    for module in modules:
        for ref in module.audit_refs:
            event_module = ref.event_module or module.name
            if event_module not in event_modules:
                raise RegistryError(
                    f"module {module.name!r} declares an audit reference for the "
                    f"events of the unknown module {event_module!r}"
                )
            if ref.kind not in entities:
                raise RegistryError(
                    f"audit reference {ref.key!r} of module {module.name!r} names "
                    f"the undeclared entity kind {ref.kind!r}"
                )
            if not ref.key:
                raise RegistryError(f"module {module.name!r} declares an empty key")
            if (event_module, ref.key) in refs:
                raise RegistryError(
                    f"audit reference {ref.key!r} of the {event_module!r} events is "
                    "declared twice"
                )
            refs[event_module, ref.key] = AuditRef(ref.key, ref.kind, event_module)
    return refs


def _check_setting(setting: RuntimeSetting) -> None:
    """Bounds only on numbers, and the default within its own rules."""
    number = isinstance(setting.default, int | float) and not isinstance(
        setting.default, bool
    )
    bounded = setting.minimum is not None or setting.maximum is not None
    if bounded and not number:
        raise RegistryError(
            f"runtime setting {setting.name!r} has bounds but is not a number"
        )
    if (
        setting.minimum is not None
        and setting.maximum is not None
        and setting.minimum > setting.maximum
    ):
        raise RegistryError(f"runtime setting {setting.name!r} has minimum > maximum")
    try:
        setting.check(setting.default)
        for choice in setting.choices:
            setting.check(choice)
    except ValueError as exc:
        raise RegistryError(f"runtime setting {setting.name!r}: {exc}") from None


def _runtime_settings(modules: tuple[Module, ...]) -> dict[str, RuntimeSetting]:
    """The core's runtime settings and every module's, each checked."""
    settings = {setting.name: setting for setting in CORE_RUNTIME_SETTINGS}
    # The reserved module name `core` keeps the two sets apart.
    settings |= _by_name(
        "runtime setting",
        [(m, s.name, s) for m in modules for s in m.runtime_settings],
    )
    env_names: dict[str, str] = {}
    for setting in settings.values():
        _check_setting(setting)
        _check_env_name(setting, env_names)
    return settings


def _check_env_name(setting: RuntimeSetting, seen: dict[str, str]) -> None:
    """Each setting gets its own environment variable, none of `Settings`."""
    env_name = setting.env_name
    if env_name in Settings.model_fields:
        raise RegistryError(
            f"runtime setting {setting.name!r} would be set by {env_name}, "
            "which is a field of Settings"
        )
    if env_name in seen:
        raise RegistryError(
            f"runtime settings {seen[env_name]!r} and {setting.name!r} share the "
            f"environment variable {env_name}"
        )
    seen[env_name] = setting.name


def _check_admin_contribution(
    module: Module, permissions: Mapping[str, Permission]
) -> None:
    """Every permission an admin contribution names is declared; badges resolve."""
    if module.admin is None:
        return
    needed = [item.permission for item in module.admin.nav]
    needed += [job.permission for job in module.admin.jobs]
    for permission in needed:
        if permission not in permissions:
            raise RegistryError(
                f"module {module.name!r} names the undeclared permission "
                f"{permission!r} in its admin contribution"
            )
    for item in module.admin.nav:
        if item.badge is not None:
            _check_badge(module.name, item.badge, module.admin.router)


def admin_prefix(module: str) -> str:
    """Where a module's admin router is mounted, relative to `API_PREFIX`."""
    # The admin module serves the panel itself; see `create_app()`.
    return "/admin" if module == "admin" else f"/admin/{module}"


def _check_badge(module: str, badge: str, router: APIRouter | None) -> None:
    """A badge names a GET route of the module's own admin router."""
    prefix = admin_prefix(module)
    path = badge.removeprefix(prefix)
    if not badge.startswith(f"{prefix}/") or any(c in badge for c in "?#\\ "):
        raise RegistryError(
            f"module {module!r}: badge {badge!r} must be a path under {prefix}/"
        )
    found = router is not None and any(
        context.path == path and "GET" in (context.methods or ())
        for context in iter_route_contexts(router.routes)
    )
    if not found:
        raise RegistryError(
            f"module {module!r}: badge {badge!r} names no GET route of its admin router"
        )


def _task_modules(modules: tuple[Module, ...]) -> dict[str, str]:
    """Map the name of every task a module defines to the module; check its labels."""
    result: dict[str, str] = {}
    for module in modules:
        for declared in _declared_tasks(module.tasks):
            task_name = declared.task_name
            if task_name in result:
                raise RegistryError(f"task {task_name!r} is declared twice")
            _check_task_labels(task_name, declared.labels)
            result[task_name] = module.name
    return result


def _check_task_labels(task_name: str, labels: Mapping[str, object]) -> None:
    """A positive `max_age_seconds`, and a `timeout` below the redelivery idle time.

    A run longer than `REDELIVERY_IDLE_MS` is handed to a second worker
    while the first still runs it.
    """
    timeout = label_seconds(labels, TIMEOUT_LABEL)
    if timeout is None or not 0 < timeout < REDELIVERY_IDLE_MS / 1000:
        raise RegistryError(
            f"task {task_name!r}: the {TIMEOUT_LABEL!r} label must be a number of "
            f"seconds above 0 and below {REDELIVERY_IDLE_MS // 1000}"
        )
    max_age = label_seconds(labels, MAX_AGE_LABEL)
    if max_age is None or max_age <= 0:
        raise RegistryError(
            f"task {task_name!r}: the {MAX_AGE_LABEL!r} label must be a number of "
            "seconds above 0"
        )


def _declared_tasks(
    tasks: ModuleType | None,
) -> list[AsyncTaskiqDecoratedTask[..., object]]:
    """The tasks defined in `tasks`, not the ones imported into it.

    `app.core.task` keeps the function's `__module__` (`functools.wraps`).
    """
    if tasks is None:
        return []
    return [
        value
        for value in vars(tasks).values()
        if isinstance(value, AsyncTaskiqDecoratedTask)
        and value.original_func.__module__ == tasks.__name__
    ]


def get_registry(request: Request) -> Registry:
    """The registry `create_app()` built, for a route dependency."""
    registry: Registry = request.app.state.registry
    return registry


RegistryDep = Annotated[Registry, Depends(get_registry)]
