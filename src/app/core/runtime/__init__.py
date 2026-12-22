"""Runtime flags, settings and kill switches, switched without a deploy.

Importing the package registers the three tables. Design:
documentation/runtime-config.md.
"""

from app.core.runtime.guard import ModuleDisabledError, module_guard
from app.core.runtime.models import FlagOverride, FlagValue, SettingValue, SubjectType
from app.core.runtime.service import (
    RuntimeConfigError,
    clear_flag,
    clear_flag_override,
    reset_setting,
    set_flag,
    set_flag_override,
    set_setting,
)
from app.core.runtime.state import (
    FlagRule,
    RuntimeEnvironmentError,
    RuntimeNotReadyError,
    RuntimeSnapshot,
    announce_change,
    flag_enabled,
    install_runtime,
    installed_registry,
    module_enabled,
    read_snapshot,
    refresh_runtime,
    reload_runtime,
    rollout_bucket,
    runtime_setting,
    setting_env_default,
    task_enabled,
)

__all__ = [
    "FlagOverride",
    "FlagRule",
    "FlagValue",
    "ModuleDisabledError",
    "RuntimeConfigError",
    "RuntimeEnvironmentError",
    "RuntimeNotReadyError",
    "RuntimeSnapshot",
    "SettingValue",
    "SubjectType",
    "announce_change",
    "clear_flag",
    "clear_flag_override",
    "flag_enabled",
    "install_runtime",
    "installed_registry",
    "module_enabled",
    "module_guard",
    "read_snapshot",
    "refresh_runtime",
    "reload_runtime",
    "reset_setting",
    "rollout_bucket",
    "runtime_setting",
    "set_flag",
    "set_flag_override",
    "set_setting",
    "setting_env_default",
    "task_enabled",
]
