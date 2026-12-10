"""What a module declares besides its routes; the registry collects it.

Naming rules and who reads each declaration:
documentation/modules.md#what-a-module-declares.
"""

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncSession
from taskiq import AsyncTaskiqDecoratedTask

PermissionScope = Literal["platform", "organization"]
RuntimeValue = bool | int | float | str
UserDataExport = Callable[[AsyncSession, uuid.UUID], Awaitable[dict[str, object]]]
UserDataErase = Callable[[AsyncSession, uuid.UUID], Awaitable[None]]
# Any: tasks differ in their parameters and return types.
AnyTask = AsyncTaskiqDecoratedTask[..., Any]


@dataclass(frozen=True, slots=True)
class Permission:
    """A permission the module checks, named `<module>:<resource>.<action>`.

    Attributes:
        name: For example `storage:file.read`.
        scope: `platform` (granted by a platform role) or `organization`
            (granted by a role inside one organization).
        description: Shown where roles are edited.
    """

    name: str
    scope: PermissionScope
    description: str


@dataclass(frozen=True, slots=True)
class Flag:
    """A feature flag, named `<module>.<flag>`; switched at runtime.

    Attributes:
        name: For example `news.comments`.
        description: Shown where flags are switched.
        default: The value until someone switches it.
        public: Readable by the frontend without signing in.
    """

    name: str
    description: str
    default: bool = False
    public: bool = False


@dataclass(frozen=True, slots=True)
class RuntimeSetting:
    """A value an admin changes at runtime, named `<module>.<setting>`.

    The type of `default` is the type of the setting.

    Attributes:
        name: For example `support.auto_close_days`.
        description: Shown where settings are edited.
        default: The value until someone changes it.
        public: Readable by the frontend without signing in.
    """

    name: str
    description: str
    default: RuntimeValue
    public: bool = False


@dataclass(frozen=True, slots=True)
class NotificationType:
    """A kind of notification, named `<module>.<type>`, for the opt-out matrix.

    Attributes:
        name: For example `support.ticket_replied`.
        description: Shown in the user's notification settings.
        mandatory: Security and legal notices; the user cannot switch them off.
        digestible: May be bundled into a daily or weekly digest.
    """

    name: str
    description: str
    mandatory: bool = False
    digestible: bool = False


@dataclass(frozen=True, slots=True)
class UserDataHooks:
    """The module's part of a user's data export and of the account deletion.

    Attributes:
        export: Returns the user's data held by the module (GDPR Art. 15, 20).
        erase: Deletes or anonymises it; runs in reverse `MODULES` order.
    """

    export: UserDataExport
    erase: UserDataErase


@dataclass(frozen=True, slots=True)
class Subscription:
    """A task that runs for every message of a topic (the outbox).

    Attributes:
        topic: A topic some module declares in `Module.topics`.
        task: Gets the message's ids as keyword arguments.
    """

    topic: str
    task: AnyTask
