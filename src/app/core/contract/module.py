"""The module contract: how a feature package plugs into the app.

`module = Module(...)` in the package `__init__`, listed once in
`app.modules.MODULES`; see documentation/modules.md and ADR 0020.
"""

from dataclasses import dataclass
from enum import StrEnum
from types import ModuleType

from fastapi import APIRouter

from app.core.contract.admin import AdminContribution
from app.core.contract.declarations import (
    AuditRef,
    EntityKind,
    Flag,
    NotificationType,
    Permission,
    RuntimeSetting,
    Subscription,
    UserDataHooks,
)


@dataclass(frozen=True, slots=True)
class Module:
    """A feature module and everything it declares.

    Registering it in `MODULES` is the only step; the registry
    (`app.core.registry`) checks and collects the declarations.

    Attributes:
        name: Unique module name, for example `support`. Prefix of the
            module's permissions (`support:`), flags, settings, topics and
            notification types (`support.`).
        router: The module's router. It carries its own `prefix` and `tags`;
            module resources use `APIRouter(lifespan=...)`.
        models: The module's ORM models module. Importing it registers the
            tables on `Base.metadata`.
        tasks: The module's taskiq tasks module (tasks declared with
            `app.core.task`).
        can_disable: Gets a kill switch `module.<name>.enabled`. False for
            modules the rest cannot run without (`users`, `auth`).
        permissions: The permissions the module checks.
        flags: Its feature flags.
        runtime_settings: Its values changeable at runtime.
        audit_events: The event types it writes to the audit trail.
        audit_failures: The members of `audit_events` that record a failure
            (a refused login); the audit search filters by them.
        entities: The kinds of its objects that others may name (audit
            references, admin links).
        audit_refs: The keys in audit `details` that hold an entity's id.
        topics: The outbox topics it publishes.
        subscriptions: Tasks that run for messages of a topic.
        notifications: Its notification types.
        user_data: Its part of the data export and the account deletion.
        admin: Its part of the admin control plane.
    """

    name: str
    router: APIRouter
    models: ModuleType | None = None
    tasks: ModuleType | None = None
    can_disable: bool = True
    permissions: tuple[Permission, ...] = ()
    flags: tuple[Flag, ...] = ()
    runtime_settings: tuple[RuntimeSetting, ...] = ()
    audit_events: type[StrEnum] | None = None
    audit_failures: tuple[StrEnum, ...] = ()
    entities: tuple[EntityKind, ...] = ()
    audit_refs: tuple[AuditRef, ...] = ()
    topics: tuple[str, ...] = ()
    subscriptions: tuple[Subscription, ...] = ()
    notifications: tuple[NotificationType, ...] = ()
    user_data: UserDataHooks | None = None
    admin: AdminContribution | None = None
