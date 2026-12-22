"""The modules page: every module with its kill switch and log level."""

import redis.asyncio as redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import (
    LogLevelOverride,
    Registry,
    get_logger,
    list_log_levels,
    log_targets,
)
from app.modules.config import crud
from app.modules.config.schemas import ModuleResponse, ModulesResponse
from app.modules.config.service.kill_switches import kill_switch_state
from app.modules.config.service.log_levels import default_level, target_state

logger = get_logger(__name__)


async def modules_overview(
    db: AsyncSession, client: redis.Redis, registry: Registry
) -> ModulesResponse:
    """Every module with its kill switch and log level, and the core's targets.

    The kill switches come from PostgreSQL, the log levels from Redis. While
    Redis is unreachable the page still shows the kill switches, which is
    when an operator may need them most.

    Args:
        db: The request's session.
        client: The Redis client of the log levels.
        registry: The app's registry.

    Returns:
        The modules in the order of `MODULES`, then `core` and its areas.
    """
    stored = await crud.stored_flags(db)
    default = default_level()
    overrides: dict[str, LogLevelOverride] | None
    try:
        overrides = {o.target: o for o in await list_log_levels(client)}
    except redis.RedisError as exc:
        logger.warning("config.log_levels_unavailable", error_type=type(exc).__name__)
        overrides = None
    module_names = {module.name for module in registry.modules}
    return ModulesResponse(
        default_level=default,
        log_levels_available=overrides is not None,
        modules=[
            ModuleResponse(
                name=module.name,
                can_disable=module.can_disable,
                kill_switch=kill_switch_state(registry, module.name, stored),
                log_level=None
                if overrides is None
                else target_state(module.name, overrides, default),
            )
            for module in registry.modules
        ],
        core_log_targets=[]
        if overrides is None
        else [
            target_state(target, overrides, default)
            for target in log_targets(registry)
            if target not in module_names
        ],
    )
