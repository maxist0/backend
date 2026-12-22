"""What a module declares besides its routes; the registry collects it.

Naming rules and who reads each declaration:
documentation/modules.md#what-a-module-declares.
"""

import math
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncSession
from taskiq import AsyncTaskiqDecoratedTask

from app.core.config import RUNTIME_ENV_PREFIX

PermissionScope = Literal["platform", "organization"]
RuntimeValue = bool | int | float | str
_TRUE_TEXTS = frozenset({"true", "on", "yes", "1"})
_FALSE_TEXTS = frozenset({"false", "off", "no", "0"})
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

    The type of `default` is the type of the setting. The environment
    variable `env_name` replaces the default in a process, and a value an
    admin stores replaces both (documentation/runtime-config.md#precedence).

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

    @property
    def env_name(self) -> str:
        """Its environment variable: `RUNTIME_` and the name upper-case, `.` as `_`."""
        return RUNTIME_ENV_PREFIX + self.name.upper().replace(".", "_")

    def parse(self, text: str) -> RuntimeValue:
        """Read `text` (a command-line or environment value) as this setting's type.

        A bool takes `true`/`false`, `on`/`off`, `yes`/`no` or `1`/`0`. The
        result is not checked against the bounds; call `check` for that.

        Raises:
            ValueError: `text` is no value of the type. The message does not
                repeat `text`.
        """
        kind = type(self.default)
        error = ValueError(f"{self.name} takes {kind.__name__}")
        if kind is bool:
            folded = text.strip().lower()
            if folded in _TRUE_TEXTS:
                return True
            if folded in _FALSE_TEXTS:
                return False
            raise error
        try:
            if kind is int:
                return int(text)
            if kind is float:
                number = float(text)
                if not math.isfinite(number):
                    raise error
                return number
        except ValueError:
            raise error from None
        return text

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
class EntityLabel:
    """What an admin sees instead of an entity's id.

    Attributes:
        label: A short name, for example a username or a role's name.
        description: A second line that tells entities of the same name
            apart, for example a user's email; None if the kind has none.
    """

    label: str
    description: str | None = None


# Labels of the entities whose ids are given; an unknown or malformed id is
# left out. One call per kind and page, so it is one query.
EntityResolver = Callable[
    [AsyncSession, Sequence[str]], Awaitable[Mapping[str, EntityLabel]]
]
# The `audit_events` columns that can point at an entity: the actor's and the
# target's pseudonym (a user) and `org_id`.
AuditColumn = Literal["actor", "target", "org"]
AUDIT_COLUMNS: tuple[AuditColumn, ...] = ("actor", "target", "org")


@dataclass(frozen=True, slots=True)
class EntityKind:
    """A kind of object other modules may name, named `<module>.<kind>`.

    The audit search shows a reference to it with its kind, and with its
    label when the admin holds `read_permission`; see
    documentation/modules.md#entities-and-audit-references and ADR 0034.

    Attributes:
        name: For example `users.user`.
        read_permission: The platform permission an admin needs to see the
            label (and, in the admin frontend, to open the object).
        resolve: Returns labels for a batch of ids; None if the kind has no
            label (only its id is shown).
        audit_columns: The `audit_events` columns that point at this kind;
            each column belongs to one kind in the whole registry.
    """

    name: str
    read_permission: str
    resolve: EntityResolver | None = None
    audit_columns: tuple[AuditColumn, ...] = ()


@dataclass(frozen=True, slots=True)
class AuditRef:
    """A key in an audit event's `details` whose value is an entity's id.

    Attributes:
        key: The key in `details`, for example `session_id`.
        kind: The name of a declared `EntityKind`.
        event_module: The module whose events carry the key; None for the
            declaring module, `core` for the core's own events.
    """

    key: str
    kind: str
    event_module: str | None = None


@dataclass(frozen=True, slots=True)
class Subscription:
    """A task that runs for every message of a topic (the outbox).

    Attributes:
        topic: A topic some module declares in `Module.topics`.
        task: Gets the message's ids as keyword arguments.
    """

    topic: str
    task: AnyTask
