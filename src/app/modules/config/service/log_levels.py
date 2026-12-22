"""Runtime log levels: set or reset a target's level in every process.

The core checks, audits and stores the change in Redis
(documentation/logging.md#runtime-log-levels).
"""

import logging
import math
import uuid
from collections.abc import Mapping

import redis.asyncio as redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import (
    CORE_TARGET,
    LogLevelError,
    LogLevelOverride,
    Registry,
    clear_log_level,
    get_logger,
    list_log_levels,
    log_targets,
    set_log_level,
)
from app.modules.config.errors import (
    LogLevelAlreadyDefaultError,
    LogLevelsUnavailableError,
    LogTargetNotFoundError,
    RuntimeChangeRefusedError,
)
from app.modules.config.schemas import (
    LogLevel,
    LogLevelOverrideResponse,
    LogTargetResponse,
    ResetRequest,
    SetLogLevelRequest,
)
from app.modules.config.service._shared import change_by

logger = get_logger(__name__)


def default_level() -> str:
    """`LOG_LEVEL` as this process applied it to the root logger."""
    return logging.getLevelName(logging.getLogger().getEffectiveLevel())


def target_state(
    target: str, overrides: Mapping[str, LogLevelOverride], default: str
) -> LogTargetResponse:
    """The level `target` logs at, and where it comes from."""
    own = overrides.get(target)
    if own is not None:
        return LogTargetResponse(
            target=target,
            override=LogLevelOverrideResponse(
                level=LogLevel(own.level), ttl_seconds=math.ceil(own.ttl_seconds)
            ),
            effective_level=own.level,
            source="override",
        )
    parent = overrides.get(CORE_TARGET)
    if parent is not None and target.startswith(f"{CORE_TARGET}."):
        return LogTargetResponse(
            target=target,
            override=None,
            effective_level=parent.level,
            source="core",
        )
    return LogTargetResponse(
        target=target, override=None, effective_level=default, source="default"
    )


def _check_target(registry: Registry, target: str) -> None:
    if target not in log_targets(registry):
        raise LogTargetNotFoundError


async def _target_after_change(
    client: redis.Redis, target: str, known: LogLevelOverride | None
) -> LogTargetResponse:
    """The target's state after a change; `known` if Redis cannot be read again.

    The change is committed by then, so an unreachable Redis must not turn
    the answer into an error.
    """
    try:
        overrides = {o.target: o for o in await list_log_levels(client)}
    except redis.RedisError as exc:
        logger.warning("config.log_levels_unavailable", error_type=type(exc).__name__)
        overrides = {} if known is None else {target: known}
    return target_state(target, overrides, default_level())


async def change_log_level(
    db: AsyncSession,
    client: redis.Redis,
    registry: Registry,
    target: str,
    body: SetLogLevelRequest,
    *,
    admin_id: uuid.UUID,
    ip_address: str | None,
) -> LogTargetResponse:
    """Set a target's level in every process for `body.ttl_seconds`.

    Args:
        db: The request's session; committed by the core.
        client: The Redis client of the log levels.
        registry: The app's registry.
        target: `<module>`, `core` or `core.<area>`.
        body: The level, the TTL and the reason.
        admin_id: The signed-in admin.
        ip_address: The admin's client address, for the audit event.

    Returns:
        The target's state after the change.

    Raises:
        LogTargetNotFoundError: An unknown target.
        RuntimeChangeRefusedError: The core refused the change.
        LogLevelsUnavailableError: Redis is unreachable; nothing changed.
    """
    _check_target(registry, target)
    actor, reason = change_by(admin_id, body.reason)
    try:
        level = await set_log_level(
            db,
            client,
            target,
            body.level.value,
            ttl_seconds=body.ttl_seconds,
            actor=actor,
            reason=reason,
            ip_address=ip_address,
        )
    except LogLevelError as exc:
        raise RuntimeChangeRefusedError(str(exc)) from None
    except redis.RedisError as exc:
        logger.warning("config.log_levels_unavailable", error_type=type(exc).__name__)
        raise LogLevelsUnavailableError from None
    logger.info(
        "config.log_level_changed",
        user_id=str(admin_id),
        target=target,
        new_level=level,
        ttl_seconds=body.ttl_seconds,
    )
    known = LogLevelOverride(target, target, level, float(body.ttl_seconds))
    return await _target_after_change(client, target, known)


async def reset_log_level(
    db: AsyncSession,
    client: redis.Redis,
    registry: Registry,
    target: str,
    body: ResetRequest,
    *,
    admin_id: uuid.UUID,
    ip_address: str | None,
) -> LogTargetResponse:
    """Return a target to `LOG_LEVEL` in every process.

    Raises:
        LogTargetNotFoundError: An unknown target.
        LogLevelAlreadyDefaultError: The target has no override.
        RuntimeChangeRefusedError: The core refused the change.
        LogLevelsUnavailableError: Redis is unreachable; nothing changed.
    """
    _check_target(registry, target)
    actor, reason = change_by(admin_id, body.reason)
    try:
        changed = await clear_log_level(
            db, client, target, actor=actor, reason=reason, ip_address=ip_address
        )
    except LogLevelError as exc:
        raise RuntimeChangeRefusedError(str(exc)) from None
    except redis.RedisError as exc:
        logger.warning("config.log_levels_unavailable", error_type=type(exc).__name__)
        raise LogLevelsUnavailableError from None
    if not changed:
        raise LogLevelAlreadyDefaultError
    logger.info("config.log_level_reset", user_id=str(admin_id), target=target)
    return await _target_after_change(client, target, None)
