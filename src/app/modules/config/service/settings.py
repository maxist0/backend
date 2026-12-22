"""Runtime settings: change a declared value, or return it to its default."""

import uuid
from collections.abc import Mapping
from typing import Literal

from sqlalchemy.ext.asyncio import AsyncSession

from app.core import (
    Registry,
    RuntimeConfigError,
    RuntimeSetting,
    SettingValue,
    get_logger,
    reset_setting,
    set_setting,
    setting_env_default,
)
from app.modules.config import crud
from app.modules.config.errors import (
    InvalidSettingValueError,
    RuntimeChangeRefusedError,
    SettingAlreadyDefaultError,
    SettingNotFoundError,
)
from app.modules.config.schemas import (
    ResetRequest,
    SetSettingRequest,
    SettingListResponse,
    SettingResponse,
)
from app.modules.config.service._shared import change_by

logger = get_logger(__name__)

type _TypeName = Literal["bool", "int", "float", "str"]
_TYPE_NAMES: Mapping[type, _TypeName] = {
    bool: "bool",
    int: "int",
    float: "float",
    str: "str",
}


def _declared_setting(registry: Registry, name: str) -> RuntimeSetting:
    declaration = registry.runtime_settings.get(name)
    if declaration is None:
        raise SettingNotFoundError
    return declaration


def _setting(declaration: RuntimeSetting, row: SettingValue | None) -> SettingResponse:
    env_default = setting_env_default(declaration.name)
    default = declaration.default if env_default is None else env_default
    value = default
    source: Literal["code", "env", "admin"] = "code" if env_default is None else "env"
    if row is not None:
        try:
            value = declaration.check(row.value)
            source = "admin"
        except ValueError:
            # The processes ignore such a row too (`read_snapshot`).
            pass
    return SettingResponse(
        name=declaration.name,
        module=declaration.name.partition(".")[0],
        description=declaration.description,
        public=declaration.public,
        type=_TYPE_NAMES[type(declaration.default)],
        default=default,
        code_default=declaration.default,
        env_default=env_default,
        value=value,
        source=source,
        changed=row is not None,
        minimum=declaration.minimum,
        maximum=declaration.maximum,
        choices=list(declaration.choices),
        updated_at=None if row is None else row.updated_at,
    )


async def settings_overview(
    db: AsyncSession, registry: Registry
) -> SettingListResponse:
    """Every declared runtime setting with its current value.

    Args:
        db: The request's session.
        registry: The app's registry.

    Returns:
        The settings sorted by name.
    """
    stored = await crud.stored_settings(db)
    return SettingListResponse(
        items=[
            _setting(registry.runtime_settings[name], stored.get(name))
            for name in sorted(registry.runtime_settings)
        ]
    )


async def change_setting(
    db: AsyncSession,
    registry: Registry,
    name: str,
    body: SetSettingRequest,
    *,
    admin_id: uuid.UUID,
    ip_address: str | None,
) -> SettingResponse:
    """Change a runtime setting.

    Raises:
        SettingNotFoundError: An undeclared setting.
        InvalidSettingValueError: A value the declaration does not allow;
            the detail names the rule.
    """
    declaration = _declared_setting(registry, name)
    actor, reason = change_by(admin_id, body.reason)
    try:
        await set_setting(
            db, name, body.value, actor=actor, reason=reason, ip_address=ip_address
        )
    except RuntimeConfigError as exc:
        raise InvalidSettingValueError(str(exc)) from None
    logger.info("config.setting_changed", user_id=str(admin_id), setting=name)
    return _setting(declaration, await crud.stored_setting(db, name))


async def reset_setting_to_default(
    db: AsyncSession,
    registry: Registry,
    name: str,
    body: ResetRequest,
    *,
    admin_id: uuid.UUID,
    ip_address: str | None,
) -> SettingResponse:
    """Return a runtime setting to its default: the environment's, else the code's.

    Raises:
        SettingNotFoundError: An undeclared setting.
        SettingAlreadyDefaultError: The setting was not changed.
        RuntimeChangeRefusedError: The core refused the change.
    """
    declaration = _declared_setting(registry, name)
    actor, reason = change_by(admin_id, body.reason)
    try:
        changed = await reset_setting(
            db, name, actor=actor, reason=reason, ip_address=ip_address
        )
    except RuntimeConfigError as exc:
        raise RuntimeChangeRefusedError(str(exc)) from None
    if not changed:
        raise SettingAlreadyDefaultError
    logger.info("config.setting_reset", user_id=str(admin_id), setting=name)
    return _setting(declaration, None)
