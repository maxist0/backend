"""Request and response models of the config admin API."""

import uuid
from datetime import datetime
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from app.core import AUDIT_REASON_MAX_LENGTH, ReasonCategory, SubjectType

# The bounds of `set_log_level` (`app.core.log_levels`); a unit test keeps
# them equal.
LOG_LEVEL_MAX_TTL_SECONDS = 3600
REASON_MIN_LENGTH = 3
# A text setting has no declared length; this only bounds the request.
SETTING_TEXT_MAX_LENGTH = 1000

type RuntimeValue = bool | int | float | str


class LogLevel(StrEnum):
    """A level a log target can be set to."""

    DEBUG = "DEBUG"
    INFO = "INFO"
    WARNING = "WARNING"
    ERROR = "ERROR"


class ChangeReason(BaseModel):
    """Why the change is made; required for every change."""

    model_config = ConfigDict(extra="forbid")

    category: ReasonCategory = Field(
        description="Kept in the audit event for as long as the event."
    )
    text: Annotated[
        str,
        StringConstraints(
            strip_whitespace=True,
            min_length=REASON_MIN_LENGTH,
            max_length=AUDIT_REASON_MAX_LENGTH,
        ),
    ] = Field(
        description="Free text, trimmed. It may name people, so it is kept with "
        "the event's client data and deleted with it after "
        "`AUDIT_PII_RETENTION_DAYS`."
    )


class ResetRequest(BaseModel):
    """Return a value to its default."""

    model_config = ConfigDict(extra="forbid")

    reason: ChangeReason


class SetLogLevelRequest(BaseModel):
    """Set a log target's level in every process for a while."""

    model_config = ConfigDict(extra="forbid")

    level: LogLevel
    ttl_seconds: int = Field(
        ge=1,
        le=LOG_LEVEL_MAX_TTL_SECONDS,
        strict=True,
        description="How long, 1 to 3600 seconds; the level reverts on its own.",
    )
    reason: ChangeReason


class SetKillSwitchRequest(BaseModel):
    """Switch a module on or off."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = Field(strict=True, description="`false` switches it off.")
    reason: ChangeReason


class SetFlagRequest(BaseModel):
    """Switch a flag for everyone, optionally with a percentage rollout."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = Field(
        strict=True,
        description="The value for callers outside the rollout and the overrides.",
    )
    rollout_percent: int | None = Field(
        default=None,
        ge=0,
        le=100,
        strict=True,
        description="That share of signed-in users gets the flag on, the rest "
        "off; anonymous callers get `enabled`. `null`: no rollout.",
    )
    reason: ChangeReason


class SetFlagOverrideRequest(BaseModel):
    """Set a flag's value for one user or one organization."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = Field(strict=True)
    reason: ChangeReason


class SetSettingRequest(BaseModel):
    """Change a runtime setting."""

    model_config = ConfigDict(extra="forbid")

    value: (
        bool
        | int
        | float
        | Annotated[str, StringConstraints(max_length=SETTING_TEXT_MAX_LENGTH)]
    ) = Field(
        description="A JSON value of the setting's `type`; an integer is "
        "accepted for a `float` setting."
    )
    reason: ChangeReason


class LogLevelOverrideResponse(BaseModel):
    """A target's own override."""

    level: LogLevel
    ttl_seconds: int = Field(description="Seconds left, rounded up.")


class LogTargetResponse(BaseModel):
    """One log target and the level it logs at."""

    target: str = Field(description="`<module>`, `core` or `core.<area>`.")
    override: LogLevelOverrideResponse | None = Field(
        description="`null`: the target has no override of its own."
    )
    effective_level: str = Field(
        description="The level it logs at: its override, the override of `core` "
        "for a `core.<area>`, or `LOG_LEVEL`."
    )
    source: Literal["override", "core", "default"] = Field(
        description="Where `effective_level` comes from."
    )


class KillSwitchResponse(BaseModel):
    """A module's kill switch."""

    module: str
    flag: str = Field(description="`module.<name>.enabled`.")
    enabled: bool = Field(
        description="`false`: the module answers 503 and its tasks are skipped."
    )
    default: bool
    differs_from_default: bool
    updated_at: datetime | None = Field(
        description="When it was last switched; `null`: never switched."
    )


class ModuleResponse(BaseModel):
    """One registered module as the modules page shows it."""

    name: str
    can_disable: bool
    kill_switch: KillSwitchResponse | None = Field(
        description="`null`: the module cannot be switched off."
    )
    log_level: LogTargetResponse | None = Field(
        description="`null` while the log levels cannot be read "
        "(`log_levels_available` is false)."
    )


class ModulesResponse(BaseModel):
    """Every registered module, and the log targets of the core."""

    default_level: str = Field(
        description="`LOG_LEVEL`, the level of every target without an override."
    )
    log_levels_available: bool = Field(
        description="`false`: the Redis server of the log levels is unreachable; "
        "the kill switches are still shown."
    )
    modules: list[ModuleResponse] = Field(description="In the order of `MODULES`.")
    core_log_targets: list[LogTargetResponse] = Field(
        description="`core`, then each `core.<area>`; empty while the log levels "
        "cannot be read."
    )


class FlagResponse(BaseModel):
    """A declared feature flag and its current global value."""

    name: str
    module: str
    description: str
    public: bool = Field(description="Readable by the frontend without signing in.")
    default: bool
    enabled: bool = Field(
        description="The value for everyone without an override and outside "
        "the rollout."
    )
    rollout_percent: int | None
    switched: bool = Field(
        description="A stored value replaces the default; only then a reset "
        "has something to do."
    )
    override_count: int
    updated_at: datetime | None = Field(
        description="When it was last switched; `null`: not switched."
    )


class FlagListResponse(BaseModel):
    """Every declared flag; kill switches are on the modules page."""

    items: list[FlagResponse] = Field(description="Sorted by name.")


class FlagOverrideResponse(BaseModel):
    """A flag's value for one user or one organization."""

    flag: str
    subject_type: SubjectType
    subject_id: uuid.UUID
    enabled: bool
    created_at: datetime


class SettingResponse(BaseModel):
    """A declared runtime setting and its current value."""

    name: str
    module: str = Field(description="The declaring module; `core` for the core's own.")
    description: str
    public: bool = Field(description="Readable by the frontend without signing in.")
    type: Literal["bool", "int", "float", "str"]
    default: RuntimeValue = Field(
        description="The value a reset returns to: `env_default` if set, "
        "otherwise `code_default`."
    )
    code_default: RuntimeValue = Field(description="The default in the code.")
    env_default: RuntimeValue | None = Field(
        description="The value of the setting's `RUNTIME_*` environment variable "
        "in the API process; `null`: not set."
    )
    value: RuntimeValue = Field(description="The current value.")
    source: Literal["code", "env", "admin"] = Field(
        description="Where `value` comes from: the code default, the environment "
        "or a value an admin stored."
    )
    changed: bool = Field(
        description="An admin stored a value (`source` is `admin`); only then a "
        "reset has something to do."
    )
    minimum: int | float | None
    maximum: int | float | None
    choices: list[RuntimeValue] = Field(description="Empty: any value of the type.")
    updated_at: datetime | None = Field(
        description="When it was last changed; `null`: not changed."
    )


class SettingListResponse(BaseModel):
    """Every declared runtime setting."""

    items: list[SettingResponse] = Field(description="Sorted by name.")


class PublicConfigResponse(BaseModel):
    """What the frontend needs before anyone signs in; the same for every caller."""

    api_version: str = Field(
        description="The deployed API's version, as in the OpenAPI document."
    )
    flags: dict[str, bool] = Field(
        description="Every feature flag a module marks public, by name, with its "
        "global value: per-user and per-organization overrides and percentage "
        "rollouts are not applied."
    )
    settings: dict[str, RuntimeValue] = Field(
        description="Every runtime setting a module marks public, by name, with "
        "its current value."
    )
