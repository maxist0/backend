"""The public configuration: the flags and settings the modules mark public."""

from app.core import Registry, RuntimeSetting, flag_enabled, runtime_setting
from app.modules.config.schemas import PublicConfigResponse


def _current(declaration: RuntimeSetting) -> bool | int | float | str:
    """The setting's current value, read as its declared type."""
    name = declaration.name
    match declaration.default:
        case bool():
            return runtime_setting(name, bool)
        case int():
            return runtime_setting(name, int)
        case float():
            return runtime_setting(name, float)
        case _:
            return runtime_setting(name, str)


def public_config(registry: Registry, api_version: str) -> PublicConfigResponse:
    """The public flags and settings with their current values.

    Read from the process's snapshot, so no database or Redis call. A flag
    is evaluated without a user or an organization: the global value.

    Args:
        registry: The app's registry.
        api_version: The deployed version (`APP_VERSION`).

    Returns:
        The configuration, the names sorted.
    """
    flags = {
        name: flag_enabled(name)
        for name in sorted(registry.flags)
        if registry.flags[name].public
    }
    settings = {
        name: _current(declaration)
        for name in sorted(registry.runtime_settings)
        if (declaration := registry.runtime_settings[name]).public
    }
    return PublicConfigResponse(api_version=api_version, flags=flags, settings=settings)
