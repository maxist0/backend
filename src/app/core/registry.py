"""The registry: every declaration of every module in `MODULES`, checked once.

`build_registry(MODULES)` runs in each composition root (API, worker, relay,
the `flag` and `setting` commands) at startup; a broken declaration stops
the process there. Rules: documentation/modules.md#what-a-module-declares,
ADR 0020.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType, ModuleType

from sqladmin import ModelView
from taskiq import AsyncTaskiqDecoratedTask

from app.core.audit.models import CORE_EVENT_PREFIX, CoreAuditEvent
from app.core.contract import (
    Flag,
    Module,
    NotificationType,
    Permission,
    RuntimeSetting,
    Subscription,
)


class RegistryError(RuntimeError):
    """A module declaration breaks a rule of the module contract."""


@dataclass(frozen=True, slots=True)
class Registry:
    """The union of the declarations of every registered module.

    Attributes:
        modules: The modules in `MODULES` order.
        permissions: Permission catalogue by name.
        flags: Feature flags by name, the kill switches included.
        kill_switches: Kill-switch flag name to its module.
        runtime_settings: Runtime settings by name.
        audit_event_types: Every audit event type, `<module>.<value>`, and
            the core's own (`core.<value>`).
        topics: Outbox topic to the module that publishes it.
        subscriptions: Outbox topic to the tasks that run for it.
        notifications: Notification types by name.
        task_modules: Task name to the module that defines the task.
        admin_views: The sqladmin views of every module.
    """

    modules: tuple[Module, ...]
    permissions: Mapping[str, Permission]
    flags: Mapping[str, Flag]
    kill_switches: Mapping[str, str]
    runtime_settings: Mapping[str, RuntimeSetting]
    audit_event_types: frozenset[str]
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

    permissions = _by_name(
        "permission",
        [(m, p.name, p) for m in modules for p in m.permissions],
        separator=":",
    )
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
    settings = _by_name(
        "runtime setting",
        [(m, s.name, s) for m in modules for s in m.runtime_settings],
    )
    for setting in settings.values():
        _check_setting(setting)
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
        if module.admin is None:
            continue
        needed = [item.permission for item in module.admin.nav]
        needed += [job.permission for job in module.admin.jobs]
        for permission in needed:
            if permission not in permissions:
                raise RegistryError(
                    f"module {module.name!r} names the undeclared permission "
                    f"{permission!r} in its admin contribution"
                )

    return Registry(
        modules=modules,
        permissions=MappingProxyType(permissions),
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


def _task_modules(modules: tuple[Module, ...]) -> dict[str, str]:
    """Map the name of every task a module defines to the module."""
    result: dict[str, str] = {}
    for module in modules:
        for task_name in _declared_task_names(module.tasks):
            if task_name in result:
                raise RegistryError(f"task {task_name!r} is declared twice")
            result[task_name] = module.name
    return result


def _declared_task_names(tasks: ModuleType | None) -> list[str]:
    """Names of the tasks defined in `tasks`, not of the ones imported into it.

    `app.core.task` keeps the function's `__module__` (`functools.wraps`).
    """
    if tasks is None:
        return []
    return [
        value.task_name
        for value in vars(tasks).values()
        if isinstance(value, AsyncTaskiqDecoratedTask)
        and value.original_func.__module__ == tasks.__name__
    ]
