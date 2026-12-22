"""Use cases of the config admin API: log levels, kill switches, flags, settings.

`public_config` is the public `GET /config`. Every change goes through the
core function that checks it, records the `core.*` audit event (with the
admin, the client address and the reason), commits and announces it to
every process. This package adds the admin
rules: a declared name or 404, a no-op reset as 409 (the core rolls back,
which would drop the idempotency key on a success path), and the pages'
reads from the source of truth (PostgreSQL, Redis). One file per use case,
re-exported here. See documentation/runtime-config.md#the-admin-api.
"""

from app.modules.config.service._shared import (
    FRONTEND_ANALYTICS_ENABLED,
    FRONTEND_LOG_LEVEL,
    MANAGE,
    READ,
)
from app.modules.config.service.flags import (
    change_flag,
    change_flag_override,
    flags_overview,
    list_flag_overrides,
    reset_flag,
    reset_flag_override,
)
from app.modules.config.service.kill_switches import change_kill_switch
from app.modules.config.service.log_levels import change_log_level, reset_log_level
from app.modules.config.service.modules import modules_overview
from app.modules.config.service.public import public_config
from app.modules.config.service.settings import (
    change_setting,
    reset_setting_to_default,
    settings_overview,
)

__all__ = [
    "FRONTEND_ANALYTICS_ENABLED",
    "FRONTEND_LOG_LEVEL",
    "MANAGE",
    "READ",
    "change_flag",
    "change_flag_override",
    "change_kill_switch",
    "change_log_level",
    "change_setting",
    "flags_overview",
    "list_flag_overrides",
    "modules_overview",
    "public_config",
    "reset_flag",
    "reset_flag_override",
    "reset_log_level",
    "reset_setting_to_default",
    "settings_overview",
]
