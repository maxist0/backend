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

    Rules the registry enforces: documentation/permissions.md#declaring-permissions.

    Attributes:
        name: For example `storage:file.read`.
        scope: `platform` (granted by a platform role) or `organization`
            (granted by a role inside one organization).
        description: Shown where roles are edited; English fallback of the
            frontend's translation.
        implies: Permissions of the same module and scope that holding this
            one grants as well.
        own: Also declares `<name>.own`, the same action limited to objects
            the caller owns; `<name>` implies it. Organization scope only.
        sensitive: Granting a role that holds it needs holding it oneself
            and a recent second factor.
        default_roles: Default roles of the scope that hold it. `superadmin`
            and `owner` hold every permission of their scope and are never
            named.
        default_roles_own: Default roles that hold only `<name>.own`.
    """

    name: str
    scope: PermissionScope
    description: str
    implies: tuple[str, ...] = ()
    own: bool = False
    sensitive: bool = False
    default_roles: tuple[str, ...] = ()
    default_roles_own: tuple[str, ...] = ()


OWN_SUFFIX = ".own"


@dataclass(frozen=True, slots=True)
class RequiredPermission:
    """The permission a route dependency checks; `create_app()` reads it.

    A dependency that checks a permission carries it as its attribute
    `required_permission`, so the app refuses to start when a route names
    an undeclared permission or one of the other scope.

    Attributes:
        name: The permission's name.
        scope: The scope the dependency checks it in.
    """

    name: str
    scope: PermissionScope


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
        minimum: Lowest allowed value of a number setting.
        maximum: Highest allowed value of a number setting.
        choices: The only allowed values, when not empty.
    """

    name: str
    description: str
    default: RuntimeValue
    public: bool = False
    minimum: int | float | None = None
    maximum: int | float | None = None
    choices: tuple[RuntimeValue, ...] = ()

    def check(self, value: object) -> RuntimeValue:
        """Return `value` as this setting's type if the setting allows it.

        An `int` is accepted for a `float` setting; a `bool` never counts
        as a number.

        Raises:
            ValueError: Another type than the default's, a number outside
                `minimum`/`maximum`, or a value not in `choices`.
        """
        checked = _as_type_of(self.default, value)
        if checked is None:
            raise ValueError(
                f"{self.name} takes {type(self.default).__name__}, "
                f"not {type(value).__name__}"
            )
        if self.choices and checked not in self.choices:
            raise ValueError(f"{self.name} must be one of {list(self.choices)}")
        if isinstance(checked, int | float) and not isinstance(checked, bool):
            if self.minimum is not None and checked < self.minimum:
                raise ValueError(f"{self.name} must be at least {self.minimum}")
            if self.maximum is not None and checked > self.maximum:
                raise ValueError(f"{self.name} must be at most {self.maximum}")
        return checked


def _as_type_of(default: RuntimeValue, value: object) -> RuntimeValue | None:
    """`value` converted to the type of `default`, or None if it has another."""
    if isinstance(default, bool):
        return value if isinstance(value, bool) else None
    if isinstance(value, bool):
        return None
    if isinstance(default, int):
        return value if isinstance(value, int) else None
    if isinstance(default, float):
        return float(value) if isinstance(value, int | float) else None
    return value if isinstance(value, str) else None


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
