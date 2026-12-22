"""The process's snapshot of flags and settings, and the functions that read it.

Each process loads the snapshot from PostgreSQL at startup and again on every
change and every `RUNTIME_RELOAD_SECONDS`; a read never touches the database
or Redis. A setting's default comes from the code or, if set, from its
`RUNTIME_*` environment variable, read once at install. See
documentation/runtime-config.md.
"""

import hashlib
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType

from prometheus_client import Counter, Gauge
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import ConfigurationError
from app.core.contract import RuntimeValue
from app.core.errors import log_unexpected_error
from app.core.logging import get_logger
from app.core.registry import Registry, kill_switch_name
from app.core.runtime.models import FlagOverride, FlagValue, SettingValue, SubjectType
from app.core.tasks import set_task_gate

logger = get_logger(__name__)

type OverrideKey = tuple[str, SubjectType, uuid.UUID]


@dataclass(frozen=True, slots=True)
class FlagRule:
    """A flag's switched value; see `FlagValue`."""

    enabled: bool
    rollout_percent: int | None = None


@dataclass(frozen=True, slots=True)
class RuntimeSnapshot:
    """The stored values that differ from the defaults, checked against the registry.

    Attributes:
        flags: Switched flags by name.
        overrides: Override value by flag, subject type and subject id.
        settings: Changed settings by name, already of the declared type.
    """

    flags: Mapping[str, FlagRule] = field(default_factory=dict[str, FlagRule])
    overrides: Mapping[OverrideKey, bool] = field(
        default_factory=dict[OverrideKey, bool]
    )
    settings: Mapping[str, RuntimeValue] = field(
        default_factory=dict[str, RuntimeValue]
    )


class RuntimeEnvironmentError(ConfigurationError):
    """A `RUNTIME_*` variable holds a value its setting does not allow.

    The message names the variable and the rule, never the value.
    """


class RuntimeNotReadyError(RuntimeError):
    """A flag or setting was read before `install_runtime` ran in this process."""


type Notify = Callable[[], Awaitable[None]]


@dataclass(slots=True)
class _Runtime:
    registry: Registry | None = None
    snapshot: RuntimeSnapshot = field(default_factory=RuntimeSnapshot)
    # Setting defaults from the environment, by setting name.
    env_defaults: Mapping[str, RuntimeValue] = field(
        default_factory=dict[str, RuntimeValue]
    )
    # Tells every process that a value changed (`app.core.control.announce`).
    notify: Notify | None = None


_runtime = _Runtime()

# In a worker, prometheus_client keeps one value per process; "min" reports
# the oldest snapshot of them, which is what an alert must see.
SNAPSHOT_LOADED = Gauge(
    "runtime_snapshot_loaded_timestamp_seconds",
    "Unix time of the last successful load of runtime flags and settings.",
    multiprocess_mode="min",
)
RELOAD_ERRORS = Counter(
    "runtime_reload_errors_total",
    "Reloads of runtime flags and settings that failed; the old values stay.",
)


def install_runtime(
    registry: Registry,
    snapshot: RuntimeSnapshot | None = None,
    *,
    notify: Notify | None = None,
    environment: Mapping[str, str] | None = None,
) -> None:
    """Make `registry` and `snapshot` (default: no changes) this process's state.

    Composition roots call it at startup (through `app.core.control`) before
    the first load; tests call it to set values without a database.

    Args:
        registry: The registry of `MODULES`.
        snapshot: Values to start with instead of the defaults.
        notify: Called after each committed change; without it the other
            processes see the change with their next periodic reload.
        environment: The `RUNTIME_*` variables (`runtime_environment`); each
            replaces the code default of its setting.

    Raises:
        RuntimeEnvironmentError: A variable holds a value its setting does
            not allow; nothing is installed.

    From then on `app.core.task` skips the tasks of a switched-off module.
    """
    env_defaults = env_setting_defaults(registry, environment or {})
    _runtime.registry = registry
    _runtime.snapshot = snapshot or RuntimeSnapshot()
    _runtime.env_defaults = MappingProxyType(env_defaults)
    _runtime.notify = notify
    set_task_gate(task_enabled)


def env_setting_defaults(
    registry: Registry, environment: Mapping[str, str]
) -> dict[str, RuntimeValue]:
    """Read each `RUNTIME_*` variable as the default of its setting.

    A variable that names no declared setting is logged as a warning and
    ignored: a removed module or a typo must not stop a deployment.

    Raises:
        RuntimeEnvironmentError: A value its setting does not allow.
    """
    by_env_name = {s.env_name: s for s in registry.runtime_settings.values()}
    defaults: dict[str, RuntimeValue] = {}
    for variable in sorted(environment):
        declaration = by_env_name.get(variable)
        if declaration is None:
            logger.warning("runtime.unknown_environment_variable", variable=variable)
            continue
        try:
            value = declaration.check(declaration.parse(environment[variable]))
        except ValueError as exc:
            raise RuntimeEnvironmentError(f"{variable}: {exc}") from None
        defaults[declaration.name] = value
    return defaults


async def announce_change() -> None:
    """Tell every process to reload; call it after the commit of a change."""
    if _runtime.notify is not None:
        await _runtime.notify()


def installed_registry() -> Registry:
    """The registry `install_runtime` set.

    Raises:
        RuntimeNotReadyError: `install_runtime` has not run in this process.
    """
    if _runtime.registry is None:
        raise RuntimeNotReadyError(
            "runtime flags and settings are not set up in this process "
            "(install_runtime)"
        )
    return _runtime.registry


async def read_snapshot(db: AsyncSession, registry: Registry) -> RuntimeSnapshot:
    """Read the stored values and keep those that fit their declaration.

    A row without a declaration (a removed module) is ignored. A stored
    value of the wrong type or out of bounds, and a rollout or override on a
    kill switch, is ignored with an error log: the default applies.
    """
    flags: dict[str, FlagRule] = {}
    for row in await db.scalars(select(FlagValue)):
        if row.name not in registry.flags:
            continue
        percent = row.rollout_percent
        if percent is not None and row.name in registry.kill_switches:
            logger.error("runtime.kill_switch_rollout_ignored", flag=row.name)
            percent = None
        flags[row.name] = FlagRule(enabled=row.enabled, rollout_percent=percent)

    overrides: dict[OverrideKey, bool] = {}
    for override in await db.scalars(select(FlagOverride)):
        if override.flag not in registry.flags:
            continue
        if override.flag in registry.kill_switches:
            logger.error("runtime.kill_switch_override_ignored", flag=override.flag)
            continue
        key = (override.flag, override.subject_type, override.subject_id)
        overrides[key] = override.enabled

    settings: dict[str, RuntimeValue] = {}
    for stored in await db.scalars(select(SettingValue)):
        declaration = registry.runtime_settings.get(stored.name)
        if declaration is None:
            continue
        try:
            settings[stored.name] = declaration.check(stored.value)
        except ValueError:
            logger.error("runtime.invalid_setting_ignored", setting=stored.name)

    return RuntimeSnapshot(
        flags=MappingProxyType(flags),
        overrides=MappingProxyType(overrides),
        settings=MappingProxyType(settings),
    )


async def reload_runtime(session_factory: async_sessionmaker[AsyncSession]) -> None:
    """Load the snapshot from the database and make it current.

    Raises:
        RuntimeNotReadyError: `install_runtime` has not run in this process.
    """
    registry = installed_registry()
    async with session_factory() as db:
        snapshot = await read_snapshot(db, registry)
    _runtime.snapshot = snapshot
    SNAPSHOT_LOADED.set_to_current_time()


async def refresh_runtime(session_factory: async_sessionmaker[AsyncSession]) -> None:
    """`reload_runtime` for the control loop: a failure is counted and logged.

    The old values stay until a later reload succeeds.
    """
    try:
        await reload_runtime(session_factory)
    except Exception as exc:  # noqa: BLE001 - the process keeps serving with the last values
        RELOAD_ERRORS.inc()
        log_unexpected_error(logger, "runtime.reload_failed", exc)


def setting_env_default(name: str) -> RuntimeValue | None:
    """The environment's default of a setting, None when the variable is unset.

    Raises:
        RuntimeNotReadyError: `install_runtime` has not run in this process.
    """
    installed_registry()
    return _runtime.env_defaults.get(name)


def rollout_bucket(flag: str, user_id: uuid.UUID) -> int:
    """The user's bucket 0 to 99 for `flag`; differs per flag for the same user."""
    digest = hashlib.sha256(f"{flag}:{user_id}".encode()).digest()
    return int.from_bytes(digest[:8]) % 100


def flag_enabled(
    name: str, *, user_id: uuid.UUID | None = None, org_id: uuid.UUID | None = None
) -> bool:
    """Whether a flag is on for this caller.

    Checked in this order: the user's override, the organization's
    override, the percentage rollout (needs `user_id`), the switched value,
    the declared default.

    Args:
        name: A flag some module declares, for example `news.comments`.
        user_id: The signed-in user, if any.
        org_id: The organization the request acts in, if any.

    Raises:
        LookupError: No module declares `name`.
        RuntimeNotReadyError: `install_runtime` has not run in this process.
    """
    flag = installed_registry().flags.get(name)
    if flag is None:
        raise LookupError(f"flag {name!r} is not declared")
    snapshot = _runtime.snapshot
    for subject_type, subject_id in (
        (SubjectType.USER, user_id),
        (SubjectType.ORG, org_id),
    ):
        if subject_id is not None:
            override = snapshot.overrides.get((name, subject_type, subject_id))
            if override is not None:
                return override
    rule = snapshot.flags.get(name)
    if rule is None:
        return flag.default
    if rule.rollout_percent is not None and user_id is not None:
        return rollout_bucket(name, user_id) < rule.rollout_percent
    return rule.enabled


def module_enabled(module: str) -> bool:
    """Whether a module's kill switch is on; True for `users` and `auth`.

    Raises:
        RuntimeNotReadyError: `install_runtime` has not run in this process.
    """
    flag = kill_switch_name(module)
    if flag not in installed_registry().kill_switches:
        return True
    rule = _runtime.snapshot.flags.get(flag)
    return True if rule is None else rule.enabled


def task_enabled(task_name: str) -> bool:
    """Whether the module that defines `task_name` is on.

    True for the core's own tasks and in a process that never installed the
    runtime (a unit test calling a task): every process that runs tasks
    installs it at startup (API lifespan, worker `WORKER_STARTUP`).
    """
    if _runtime.registry is None:
        return True
    module = _runtime.registry.task_modules.get(task_name)
    return module is None or module_enabled(module)


def runtime_setting[T: (bool, int, float, str)](name: str, kind: type[T]) -> T:
    """The current value of a runtime setting.

    The value an admin stored, else the environment's default, else the
    code's (documentation/runtime-config.md#precedence).

    Args:
        name: A setting some module declares, for example
            `support.auto_close_days`.
        kind: The declared type; `runtime_setting("x.days", int)`.

    Raises:
        LookupError: No module declares `name`.
        TypeError: `kind` is not the declared type.
        RuntimeNotReadyError: `install_runtime` has not run in this process.
    """
    declaration = installed_registry().runtime_settings.get(name)
    if declaration is None:
        raise LookupError(f"runtime setting {name!r} is not declared")
    # `type(...) is`, not isinstance: a bool setting is no int setting.
    if type(declaration.default) is not kind:
        raise TypeError(
            f"runtime setting {name!r} is {type(declaration.default).__name__}, "
            f"not {kind.__name__}"
        )
    value = _runtime.snapshot.settings.get(
        name, _runtime.env_defaults.get(name, declaration.default)
    )
    if not isinstance(value, kind):  # pragma: no cover - read_snapshot checked it
        raise TypeError(f"runtime setting {name!r} holds a value of another type")
    return value
