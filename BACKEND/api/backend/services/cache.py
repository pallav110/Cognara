import json
import logging
import os
import redis.asyncio as redis
from typing import Optional
from config.settings import REDIS_HOST, REDIS_PORT, REDIS_DB, REDIS_PASSWORD

logger = logging.getLogger(__name__)

# Socket timeouts for Redis.
#
# `redis.from_url` is lazy: it never opens a socket, so `connect()` "succeeds"
# even when Redis is unreachable. The *first command* then blocks on the TCP
# connect for the OS default (minutes) -- and the caller waits with it. The
# progress tracker in the KB pipeline writes to Redis on every profiled
# table, so an unreachable Redis stalled the whole pipeline rather than
# skipping the progress write.
#
# A bounded connect makes the failure fast and local: the command raises, the
# caller degrades, and the pipeline keeps going.
REDIS_CONNECT_TIMEOUT_SECONDS = float(os.getenv("REDIS_CONNECT_TIMEOUT_SECONDS", "3") or 3)
REDIS_SOCKET_TIMEOUT_SECONDS = float(os.getenv("REDIS_SOCKET_TIMEOUT_SECONDS", "5") or 5)


class RedisManager:
    def __init__(self):
        self.client: Optional[redis.Redis] = None

    async def connect(self):
        """Initialize Redis connection."""
        if not self.client:
            try:
                self.client = redis.from_url(
                    f"redis://{REDIS_HOST}:{REDIS_PORT}/{REDIS_DB}",
                    password=REDIS_PASSWORD,
                    socket_connect_timeout=REDIS_CONNECT_TIMEOUT_SECONDS,
                    socket_timeout=REDIS_SOCKET_TIMEOUT_SECONDS,
                    retry_on_timeout=False,
                )
                logger.info("Redis connection established.")
            except Exception as e:
                logger.error(f"Failed to connect to Redis: {e}")

    async def close(self):
        """Close Redis connection."""
        if self.client:
            await self.client.close()
            logger.info("Redis connection closed.")

    @property
    def redis_client(self) -> Optional[redis.Redis]:
        """Accessor for the underlying client."""
        return self.client

# Global instance
redis_manager = RedisManager()

async def get_from_cache(key: str) -> Optional[dict]:
    """Retrieve data from Redis cache."""
    if not redis_manager.redis_client:
        return None
    
    try:
        cached_data = await redis_manager.redis_client.get(key)
        if cached_data:
            return json.loads(cached_data)
        return None
    except json.JSONDecodeError as e:
        logger.warning(f"Cache JSON parse error for key {key[:50]}: {e}")
        return None
    except redis.RedisError as e:
        logger.warning(f"Redis GET error: {e}")
        return None

async def set_in_cache(key: str, data: dict, ttl: int = 300) -> bool:
    """Store data in Redis cache with automatic expiration."""
    if not redis_manager.redis_client:
        return False
    
    try:
        json_data = json.dumps(data, default=str)
        await redis_manager.redis_client.setex(key, ttl, json_data)
        return True
    except redis.RedisError as e:
        logger.warning(f"Redis SET error: {e}")
        return False


async def invalidate_cache_pattern(pattern: str) -> int:
    """
    Invalidate (delete) all cache keys matching a pattern.
    Useful when schema changes or connection is updated.
    """
    if not redis_manager.redis_client:
        return 0
    
    try:
        keys_to_delete = []
        async for key in redis_manager.redis_client.scan_iter(match=pattern):
            keys_to_delete.append(key)
        
        if keys_to_delete:
            deleted_count = await redis_manager.redis_client.delete(*keys_to_delete)
            logger.info(f"Cache invalidated: {deleted_count} keys matching '{pattern}'")
            return deleted_count
        return 0
            
    except redis.RedisError as e:
        logger.warning(f"Redis invalidation error for pattern '{pattern}': {e}")
        return 0
