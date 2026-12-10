"""Redis client (`RedisDep`), the `@cached` / `invalidate` cache, `rate_limit_store`.

Nothing connects at import time; the lifespan opens and closes them. Rules
for cached values and keys: documentation/redis.md#cache.
"""

from collections.abc import Awaitable, Callable
from typing import Annotated, Any

import redis.asyncio as redis
from cashews import Cache
from cashews.picklers import PicklerType
from fastapi import Depends, Request

from app.core.config import Settings
from app.core.logging import get_logger

logger = get_logger(__name__)

# cashews binds decorators to a `Cache` object at import; the lifespan
# configures its backend.
_cache = Cache(name="app")
rate_limit_store = Cache(name="rate_limit")

# Bound, in seconds, for opening a connection to Redis and for waiting for a
# free one in the rate limiter's pool. A limit check fails open when Redis is
# unreachable, and without these bounds every request would first wait for
# redis-py's 5 s connect timeout or cashews' 10 s pool wait. Commands are
# bounded by cashews' default socket timeout of 1 s.
_RATE_LIMIT_STORE_TIMEOUT = 1.0


async def open_redis(settings: Settings) -> redis.Redis:
    """Create the async Redis client and check that the server answers.

    Raises:
        redis.RedisError: The ping failed; the client is closed first.
    """
    client = redis.Redis(
        host=settings.CACHE_HOST,
        port=settings.CACHE_PORT,
        db=settings.CACHE_DB,
        password=settings.CACHE_PASSWORD,
        max_connections=settings.CACHE_MAX_CONNECTIONS,
    )
    try:
        await client.ping()  # pyright: ignore[reportUnknownMemberType] - redis-py leaves `**kwargs` of ping() unannotated
    except redis.RedisError as exc:
        await client.aclose()
        logger.error("cache.connect_failed", error_type=type(exc).__name__)
        raise
    logger.info("cache.redis_connected")
    return client


async def close_redis(client: redis.Redis) -> None:
    """Close the Redis client and its connection pool."""
    await client.aclose()
    logger.info("cache.redis_closed")


def get_redis(request: Request) -> redis.Redis:
    """Return the Redis client the lifespan stored on `app.state`."""
    client: redis.Redis = request.app.state.redis
    return client


RedisDep = Annotated[redis.Redis, Depends(get_redis)]


def setup_cache(settings: Settings) -> None:
    """Point the cache and the rate-limit store at the server of `RedisDep`.

    Each gets its own pool from the URL (cashews takes no client); opens no
    connection.
    """
    url = f"redis://{settings.CACHE_HOST}:{settings.CACHE_PORT}/{settings.CACHE_DB}"
    # JSON, never cashews' default pickle: unpickling what Redis holds runs
    # code chosen by whoever can write to Redis.
    _cache.setup(
        url,
        password=settings.CACHE_PASSWORD,
        max_connections=settings.CACHE_MAX_CONNECTIONS,
        pickle_type=PicklerType.JSON.value,
    )
    rate_limit_store.setup(
        url,
        password=settings.CACHE_PASSWORD,
        max_connections=settings.CACHE_MAX_CONNECTIONS,
        pickle_type=PicklerType.JSON.value,
        # Raise on a Redis error instead of answering None and logging every
        # command: the rate limiter counts the outage and fails open.
        suppress=False,
        socket_connect_timeout=_RATE_LIMIT_STORE_TIMEOUT,
        wait_for_connection_timeout=_RATE_LIMIT_STORE_TIMEOUT,
    )


async def close_cache() -> None:
    """Close the connection pools of the cache and the rate-limit store."""
    await _cache.close()
    await rate_limit_store.close()


def cached[**P, R](
    ttl: int | float | str | Callable[..., Any], key: str
) -> Callable[[Callable[P, Awaitable[R]]], Callable[P, Awaitable[R]]]:
    """Cache the return value of an async function in Redis.

    Args:
        ttl: Lifetime in seconds, or a string such as `"5m"`. A callable is
            called with the function's arguments on each store, so it can
            read the TTL from `get_settings()` at call time.
        key: Key template formatted with the function's arguments, for
            example `"profile:{user_id}"`. It must contain every argument
            that changes the result; a missing `{user_id}` serves one user's
            data to another.

    Returns:
        The decorator. The decorated function must return JSON types.
    """
    decorator: Callable[[Callable[P, Awaitable[R]]], Callable[P, Awaitable[R]]] = (
        _cache(ttl=ttl, key=key)
    )
    return decorator


async def invalidate(pattern: str) -> None:
    """Delete every cached value whose key matches `pattern` (glob, `*`).

    Call it in the service after each mutation that changes cached data,
    for example `await invalidate(f"profile:{user_id}")`.
    """
    await _cache.delete_match(pattern)
