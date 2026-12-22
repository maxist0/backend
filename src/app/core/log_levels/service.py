"""Changing runtime log levels: checked, audited, written to Redis, announced.

Each function is one use case. The audit event and the Redis write succeed
or fail together: a failed commit undoes the Redis write. The CLI calls them
today, the `config` module's admin API too. See
documentation/logging.md#runtime-log-levels.
"""

from dataclasses import dataclass

import redis.asyncio as redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit.models import CoreAuditEvent
from app.core.audit.write import Actor, AuditReason, record_audit
from app.core.log_levels.state import (
    LOG_LEVELS_KEY,
    MAX_TTL_SECONDS,
    LogLevelError,
    LogLevelOverride,
    announce_log_levels,
    check_level,
    check_ttl,
    decode_override,
    encode_override,
    logger_name,
    read_overrides,
    redis_now_ms,
)
from app.core.logging import get_logger
from app.core.runtime.state import installed_registry

logger = get_logger(__name__)

# The stored value of a field before a change, to undo the write.
type _Raw = bytes | str | None


async def set_log_level(  # noqa: PLR0913 - the change, who made it, why and from where
    db: AsyncSession,
    client: redis.Redis,
    target: str,
    level: str,
    *,
    ttl_seconds: int,
    actor: Actor,
    reason: AuditReason | None = None,
    ip_address: str | None = None,
) -> str:
    """Set the level of `target` in every process for `ttl_seconds`.

    Args:
        db: A session without an open transaction; committed here.
        client: The Redis client of the cache instance.
        target: `<module>`, `core` or `core.<area>`.
        level: `DEBUG`, `INFO`, `WARNING` or `ERROR`, in any case.
        ttl_seconds: 1 to 3600; the level reverts after it.
        actor: Who changes it.
        reason: Why, for the audit event.
        ip_address: The client address of an admin request, for the audit
            event.

    Returns:
        The level as stored, in upper case.

    Raises:
        LogLevelError: An unknown target or level, or a TTL out of bounds.
        redis.RedisError: Redis is unreachable; nothing changed.
        RuntimeNotReadyError: `install_runtime` has not run in this process.
    """
    logger_name(target, installed_registry())
    level = check_level(level)
    check_ttl(ttl_seconds)
    now_ms = await redis_now_ms(client)
    raw, old_level = await _previous(client, target, now_ms)
    await _audit(
        db,
        target,
        old=old_level,
        new=level,
        ttl_seconds=ttl_seconds,
        change=_Change(actor, reason, ip_address),
    )
    async with client.pipeline(transaction=True) as pipe:
        pipe.hset(
            LOG_LEVELS_KEY, target, encode_override(level, now_ms + ttl_seconds * 1000)
        )
        _keep_key(pipe)
        await pipe.execute()
    await _commit_or_restore(db, client, target, raw)
    await announce_log_levels()
    return level


async def clear_log_level(
    db: AsyncSession,
    client: redis.Redis,
    target: str,
    *,
    actor: Actor,
    reason: AuditReason | None = None,
    ip_address: str | None = None,
) -> bool:
    """Return `target` to the process's `LOG_LEVEL` in every process.

    `reason` and `ip_address` go into the audit event, as in `set_log_level`.

    Returns:
        False when `target` had no override (nothing to do, no audit event).

    Raises:
        LogLevelError: An unknown target.
        redis.RedisError: Redis is unreachable; nothing changed.
    """
    logger_name(target, installed_registry())
    raw, old_level = await _previous(client, target, await redis_now_ms(client))
    if old_level is None:
        return False
    await _audit(
        db,
        target,
        old=old_level,
        new=None,
        ttl_seconds=None,
        change=_Change(actor, reason, ip_address),
    )
    await client.hdel(LOG_LEVELS_KEY, target)
    await _commit_or_restore(db, client, target, raw)
    await announce_log_levels()
    return True


async def list_log_levels(client: redis.Redis) -> list[LogLevelOverride]:
    """The current overrides, sorted by target.

    Raises:
        redis.RedisError: Redis is unreachable.
    """
    overrides = await read_overrides(client, installed_registry())
    return sorted(overrides, key=lambda override: override.target)


async def _previous(
    client: redis.Redis, target: str, now_ms: int
) -> tuple[_Raw, str | None]:
    """The stored value and its level; no level when expired or malformed."""
    raw: _Raw = await client.hget(LOG_LEVELS_KEY, target)
    if raw is None:
        return None, None
    try:
        level, expires_at_ms = decode_override(raw)
    except LogLevelError:
        return raw, None
    return raw, level if expires_at_ms > now_ms else None


def _keep_key(pipe: redis.client.Pipeline) -> None:
    """Let the whole hash expire one maximum TTL after the last write.

    Every live field was written no later than now with at most that TTL,
    so this never drops one; it only removes leftovers of expired fields.
    """
    pipe.expire(LOG_LEVELS_KEY, MAX_TTL_SECONDS)


async def _commit_or_restore(
    db: AsyncSession, client: redis.Redis, target: str, raw: _Raw
) -> None:
    """Commit the audit event; if that fails, put the previous Redis state back."""
    try:
        await db.commit()
    except BaseException:
        try:
            async with client.pipeline(transaction=True) as pipe:
                if raw is None:
                    pipe.hdel(LOG_LEVELS_KEY, target)
                else:
                    pipe.hset(LOG_LEVELS_KEY, target, raw)
                    _keep_key(pipe)
                await pipe.execute()
        except redis.RedisError as exc:
            logger.error(
                "logging.override_restore_failed",
                target=target,
                error_type=type(exc).__name__,
            )
        raise


@dataclass(frozen=True, slots=True)
class _Change:
    """Who makes a change, why, and from where."""

    actor: Actor
    reason: AuditReason | None
    ip_address: str | None


async def _audit(
    db: AsyncSession,
    target: str,
    *,
    old: str | None,
    new: str | None,
    ttl_seconds: int | None,
    change: _Change,
) -> None:
    """None for `old` or `new` means no override."""
    await record_audit(
        db,
        CoreAuditEvent.LOG_LEVEL_CHANGED.event_type,
        actor_type=change.actor.actor_type,
        actor_user_id=change.actor.user_id,
        ip_address=change.ip_address,
        reason=change.reason,
        details={
            "target": target,
            "old_level": old,
            "new_level": new,
            "ttl_seconds": ttl_seconds,
        },
    )
