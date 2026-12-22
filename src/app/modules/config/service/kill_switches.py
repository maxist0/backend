"""Kill switches: switch a module off and on again in every process."""

import uuid
from collections.abc import Mapping

from sqlalchemy.ext.asyncio import AsyncSession

from app.core import (
    FlagValue,
    Registry,
    RuntimeConfigError,
    get_logger,
    kill_switch_name,
    set_flag,
)
from app.modules.config import crud
from app.modules.config.errors import KillSwitchNotFoundError, RuntimeChangeRefusedError
from app.modules.config.schemas import KillSwitchResponse, SetKillSwitchRequest
from app.modules.config.service._shared import change_by

logger = get_logger(__name__)


def kill_switch_state(
    registry: Registry, module: str, stored: Mapping[str, FlagValue]
) -> KillSwitchResponse | None:
    """A module's kill switch from the stored flags; None if it has none."""
    name = kill_switch_name(module)
    if name not in registry.kill_switches:
        return None
    default = registry.flags[name].default
    row = stored.get(name)
    enabled = default if row is None else row.enabled
    return KillSwitchResponse(
        module=module,
        flag=name,
        enabled=enabled,
        default=default,
        differs_from_default=enabled != default,
        updated_at=None if row is None else row.updated_at,
    )


async def change_kill_switch(
    db: AsyncSession,
    registry: Registry,
    module: str,
    body: SetKillSwitchRequest,
    *,
    admin_id: uuid.UUID,
    ip_address: str | None,
) -> KillSwitchResponse:
    """Switch a module on or off in every process.

    Args:
        db: The request's session; committed by the core.
        registry: The app's registry.
        module: A module that can be switched off.
        body: On or off, and the reason.
        admin_id: The signed-in admin.
        ip_address: The admin's client address, for the audit event.

    Returns:
        The kill switch after the change.

    Raises:
        KillSwitchNotFoundError: No such module, or one without a kill switch.
        RuntimeChangeRefusedError: The core refused the change.
    """
    name = kill_switch_name(module)
    if name not in registry.kill_switches:
        raise KillSwitchNotFoundError
    actor, reason = change_by(admin_id, body.reason)
    try:
        await set_flag(
            db,
            name,
            enabled=body.enabled,
            actor=actor,
            reason=reason,
            ip_address=ip_address,
        )
    except RuntimeConfigError as exc:
        raise RuntimeChangeRefusedError(str(exc)) from None
    logger.info(
        "config.kill_switch_changed",
        user_id=str(admin_id),
        module=module,
        enabled=body.enabled,
    )
    row = await crud.stored_flag(db, name)
    response = kill_switch_state(registry, module, {} if row is None else {name: row})
    if response is None:  # pragma: no cover - checked above
        raise KillSwitchNotFoundError
    return response
