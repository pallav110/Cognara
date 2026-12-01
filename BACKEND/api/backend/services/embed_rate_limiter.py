"""
Global Gemini embedding rate limiter — Redis-backed, cross-process.

Enforces a 2700 texts/min sliding window shared across all containers (api + worker).
Falls back to in-process asyncio/threading locks if Redis is unavailable.
"""
from __future__ import annotations

import asyncio
import logging
import threading
import time
import uuid
from typing import Any, Optional

logger = logging.getLogger(__name__)

_TEXTS_PER_MINUTE = 2700
_REDIS_KEY = "gemini:embed:rate_window"

# ---------------------------------------------------------------------------
# Lua script — atomic sliding-window check-and-acquire.
# Each entry stored as "{uuid}:{count}" with score=epoch_ms.
# Evicts entries older than 60s, sums remaining counts, acquires if room exists.
# Returns [1, 0] on success, [0, oldest_score_ms] when quota is full.
# ---------------------------------------------------------------------------
_LUA_SCRIPT = """
local key = KEYS[1]
local now    = tonumber(ARGV[1])
local limit  = tonumber(ARGV[2])
local count  = tonumber(ARGV[3])
local member = ARGV[4]

redis.call('ZREMRANGEBYSCORE', key, '-inf', now - 60000)

local members = redis.call('ZRANGE', key, 0, -1)
local used = 0
for _, m in ipairs(members) do
    local c = tonumber(string.match(m, ':(%d+)$'))
    if c then used = used + c end
end

if used + count <= limit then
    redis.call('ZADD', key, now, member .. ':' .. count)
    redis.call('EXPIRE', key, 120)
    return {1, 0}
else
    local oldest = redis.call('ZRANGE', key, 0, 0, 'WITHSCORES')
    if #oldest >= 2 then
        return {0, tonumber(oldest[2])}
    end
    return {0, now}
end
"""

# ---------------------------------------------------------------------------
# Async Redis client
# ---------------------------------------------------------------------------
_async_redis: Optional[Any] = None
_async_redis_lock: Optional[asyncio.Lock] = None


def _get_async_lock() -> asyncio.Lock:
    global _async_redis_lock
    if _async_redis_lock is None:
        _async_redis_lock = asyncio.Lock()
    return _async_redis_lock


async def _get_async_redis() -> Optional[Any]:
    global _async_redis
    if _async_redis is not None:
        return _async_redis
    async with _get_async_lock():
        if _async_redis is not None:
            return _async_redis
        try:
            import redis.asyncio as aioredis
            from config.settings import REDIS_HOST, REDIS_PORT, REDIS_DB, REDIS_PASSWORD
            client = aioredis.from_url(
                f"redis://{REDIS_HOST}:{REDIS_PORT}/{REDIS_DB}",
                password=REDIS_PASSWORD or None,
                decode_responses=False,
            )
            await client.ping()
            _async_redis = client
            logger.info("[EmbedRateLimit] Async Redis connected (key=%s)", _REDIS_KEY)
        except Exception as e:
            logger.warning("[EmbedRateLimit] Redis unavailable — using in-process fallback: %s", e)
            _async_redis = None
    return _async_redis


# ---------------------------------------------------------------------------
# In-process async fallback (single-process only)
# ---------------------------------------------------------------------------
_async_fallback_lock: Optional[asyncio.Lock] = None
_async_embed_window: list = []


def _get_async_fallback_lock() -> asyncio.Lock:
    global _async_fallback_lock
    if _async_fallback_lock is None:
        _async_fallback_lock = asyncio.Lock()
    return _async_fallback_lock


async def _fallback_async_acquire(num_texts: int) -> None:
    lock = _get_async_fallback_lock()
    async with lock:
        while True:
            now = time.monotonic()
            cutoff = now - 60.0
            while _async_embed_window and _async_embed_window[0][0] <= cutoff:
                _async_embed_window.pop(0)
            used = sum(n for _, n in _async_embed_window)
            if used + num_texts <= _TEXTS_PER_MINUTE:
                _async_embed_window.append((now, num_texts))
                return
            sleep_for = _async_embed_window[0][0] + 60.0 - now + 0.05
            logger.debug("[EmbedRateLimit] In-process async quota full (%d/%d), sleeping %.1fs", used, _TEXTS_PER_MINUTE, sleep_for)
            await asyncio.sleep(max(sleep_for, 0.1))


async def async_acquire_embed_quota(num_texts: int) -> None:
    """Block until the global 60s window has room for num_texts embeddings (async path)."""
    client = await _get_async_redis()
    if client is None:
        await _fallback_async_acquire(num_texts)
        return

    script = client.register_script(_LUA_SCRIPT)
    while True:
        now_ms = int(time.time() * 1000)
        member = uuid.uuid4().hex
        result = await script(
            keys=[_REDIS_KEY],
            args=[now_ms, _TEXTS_PER_MINUTE, num_texts, member],
        )
        acquired = int(result[0])
        if acquired:
            return
        oldest_ms = int(result[1])
        sleep_ms = (oldest_ms + 60000) - now_ms + 50
        sleep_s = max(sleep_ms / 1000.0, 0.1)
        logger.debug("[EmbedRateLimit] Redis quota full, sleeping %.1fs", sleep_s)
        await asyncio.sleep(sleep_s)


# ---------------------------------------------------------------------------
# Sync Redis client (for vector_db.py which is called synchronously)
# ---------------------------------------------------------------------------
_sync_redis: Optional[Any] = None
_sync_redis_init_lock = threading.Lock()


def _get_sync_redis() -> Optional[Any]:
    global _sync_redis
    if _sync_redis is not None:
        return _sync_redis
    with _sync_redis_init_lock:
        if _sync_redis is not None:
            return _sync_redis
        try:
            import redis as sync_redis
            from config.settings import REDIS_HOST, REDIS_PORT, REDIS_DB, REDIS_PASSWORD
            client = sync_redis.Redis(
                host=REDIS_HOST,
                port=int(REDIS_PORT),
                db=int(REDIS_DB),
                password=REDIS_PASSWORD or None,
                decode_responses=False,
                socket_connect_timeout=2,
            )
            client.ping()
            _sync_redis = client
            logger.info("[EmbedRateLimit] Sync Redis connected (key=%s)", _REDIS_KEY)
        except Exception as e:
            logger.warning("[EmbedRateLimit] Sync Redis unavailable — using in-process fallback: %s", e)
            _sync_redis = None
    return _sync_redis


# ---------------------------------------------------------------------------
# In-process sync fallback (single-process only)
# ---------------------------------------------------------------------------
_sync_fallback_lock = threading.Lock()
_sync_embed_window: list = []


def _fallback_sync_acquire(num_texts: int) -> None:
    with _sync_fallback_lock:
        while True:
            now = time.monotonic()
            cutoff = now - 60.0
            while _sync_embed_window and _sync_embed_window[0][0] <= cutoff:
                _sync_embed_window.pop(0)
            used = sum(n for _, n in _sync_embed_window)
            if used + num_texts <= _TEXTS_PER_MINUTE:
                _sync_embed_window.append((now, num_texts))
                return
            sleep_for = _sync_embed_window[0][0] + 60.0 - now + 0.05
            logger.debug("[EmbedRateLimit] In-process sync quota full (%d/%d), sleeping %.1fs", used, _TEXTS_PER_MINUTE, sleep_for)
            time.sleep(max(sleep_for, 0.1))


def sync_acquire_embed_quota(num_texts: int) -> None:
    """Block until the global 60s window has room for num_texts embeddings (sync path)."""
    client = _get_sync_redis()
    if client is None:
        _fallback_sync_acquire(num_texts)
        return

    script = client.register_script(_LUA_SCRIPT)
    while True:
        now_ms = int(time.time() * 1000)
        member = uuid.uuid4().hex
        result = script(
            keys=[_REDIS_KEY],
            args=[now_ms, _TEXTS_PER_MINUTE, num_texts, member],
        )
        acquired = int(result[0])
        if acquired:
            return
        oldest_ms = int(result[1])
        sleep_ms = (oldest_ms + 60000) - now_ms + 50
        sleep_s = max(sleep_ms / 1000.0, 0.1)
        logger.debug("[EmbedRateLimit] Redis sync quota full, sleeping %.1fs", sleep_s)
        time.sleep(sleep_s)
