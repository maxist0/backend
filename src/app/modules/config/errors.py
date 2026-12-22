"""Error codes of the config module."""

from app.core import AppError, BadRequest, Conflict, NotFound


class LogTargetNotFoundError(NotFound):
    """The target is neither a registered module, `core`, nor `core.<area>`."""

    code = "log_target_not_found"
    detail = "No module or core area has this name"


class KillSwitchNotFoundError(NotFound):
    """No registered module has this name, or the module has no kill switch."""

    code = "kill_switch_not_found"
    detail = "No module with a kill switch has this name"


class FlagNotFoundError(NotFound):
    """No module declares this flag; kill switches are changed as modules."""

    code = "flag_not_found"
    detail = "No module declares this flag"


class FlagOverrideNotFoundError(NotFound):
    """The flag has no override for this user or organization."""

    code = "flag_override_not_found"
    detail = "The flag has no override for this subject"


class SettingNotFoundError(NotFound):
    """No module declares this runtime setting."""

    code = "setting_not_found"
    detail = "No module declares this runtime setting"


class LogLevelAlreadyDefaultError(Conflict):
    """The target has no override, so there is nothing to reset."""

    code = "log_level_already_default"
    detail = "The target already logs at LOG_LEVEL"


class FlagAlreadyDefaultError(Conflict):
    """The flag was not switched, so there is nothing to reset."""

    code = "flag_already_default"
    detail = "The flag already has its declared default"


class SettingAlreadyDefaultError(Conflict):
    """The setting was not changed, so there is nothing to reset."""

    code = "setting_already_default"
    detail = "The setting already has its declared default"


class InvalidSettingValueError(BadRequest):
    """The value does not fit the setting's declaration (type, bounds, choices)."""

    code = "invalid_setting_value"
    detail = "The value does not fit the setting's declaration"


class RuntimeChangeRefusedError(BadRequest):
    """The core's rules refused a flag or log-level change; the detail says why."""

    code = "runtime_change_refused"
    detail = "The change is not allowed"


class LogLevelsUnavailableError(AppError):
    """503: the Redis server that holds the log levels is unreachable."""

    status = 503
    code = "log_levels_unavailable"
    detail = "Log levels cannot be changed right now; nothing was changed."
