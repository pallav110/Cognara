"""Owner-safe Redis sync lock for MetaKB."""

from __future__ import annotations

import asyncio
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Optional

from metakb.errors import (
    MetaKBLockContentionError,
    MetaKBLockUnavailableError,
    MetaKBSyncFenceLostError,
)
from services.cache import redis_manager

_RELEASE_LUA = """
if redis.call("get", KEYS[1]) == ARGV[1] then
    return redis.call("del", KEYS[1])
else
    return 0
end
"""

_RENEW_LUA = """
if redis.call("get", KEYS[1]) == ARGV[1] then
    return redis.call("expire", KEYS[1], ARGV[2])
else
    return 0
end
"""


def sync_lock_key(company_code: str, connection_id: int) -> str:
    return f"metakb:sync:{company_code}:{connection_id}"


def _redis_client():
    return redis_manager.redis_client


async def acquire_sync_lock(
    *,
    company_code: str,
    connection_id: int,
    lease_seconds: int,
) -> str:
    client = _redis_client()
    if client is None:
        raise MetaKBLockUnavailableError("Redis is unavailable for MetaKB sync lock")

    token = secrets.token_hex(16)
    key = sync_lock_key(company_code, connection_id)
    acquired = await client.set(key, token, nx=True, ex=lease_seconds)
    if not acquired:
        raise MetaKBLockContentionError(
            "Another MetaKB sync is active for this connection"
        )
    return token


async def renew_sync_lock(
    *,
    company_code: str,
    connection_id: int,
    token: str,
    lease_seconds: int,
) -> bool:
    client = _redis_client()
    if client is None:
        return False
    key = sync_lock_key(company_code, connection_id)
    result = await client.eval(_RENEW_LUA, 1, key, token, str(lease_seconds))
    return bool(result)


async def release_sync_lock(
    *,
    company_code: str,
    connection_id: int,
    token: str,
) -> bool:
    client = _redis_client()
    if client is None:
        return False
    key = sync_lock_key(company_code, connection_id)
    result = await client.eval(_RELEASE_LUA, 1, key, token)
    return bool(result)


@asynccontextmanager
async def maintain_sync_lock(
    *,
    company_code: str,
    connection_id: int,
    token: str,
    lease_seconds: int,
    heartbeat_seconds: int,
    on_heartbeat: Optional[Callable[[], Awaitable[None]]] = None,
) -> AsyncIterator[asyncio.Event]:
    """Renew the sync lock and optional run heartbeat until the context exits.

    Yields an ``asyncio.Event`` set when Redis lease renewal fails. Callers should
    check it from cooperative heartbeat callbacks and treat a set event as fatal.
    """
    stop = asyncio.Event()
    fence_lost = asyncio.Event()
    pending_db_heartbeat: asyncio.Task[None] | None = None

    async def _run_db_heartbeat_safe() -> None:
        if on_heartbeat is None:
            return
        try:
            await on_heartbeat()
        except Exception:
            pass

    def _schedule_db_heartbeat() -> None:
        nonlocal pending_db_heartbeat
        if on_heartbeat is None:
            return
        if pending_db_heartbeat is not None and not pending_db_heartbeat.done():
            return
        pending_db_heartbeat = asyncio.create_task(_run_db_heartbeat_safe())

    async def _heartbeat_loop() -> None:
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), timeout=heartbeat_seconds)
                return
            except asyncio.TimeoutError:
                renewed = await renew_sync_lock(
                    company_code=company_code,
                    connection_id=connection_id,
                    token=token,
                    lease_seconds=lease_seconds,
                )
                if not renewed:
                    fence_lost.set()
                    return
                _schedule_db_heartbeat()

    task = asyncio.create_task(_heartbeat_loop())
    try:
        yield fence_lost
    finally:
        stop.set()
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        if pending_db_heartbeat is not None and not pending_db_heartbeat.done():
            pending_db_heartbeat.cancel()
            try:
                await pending_db_heartbeat
            except asyncio.CancelledError:
                pass
        if fence_lost.is_set():
            raise MetaKBSyncFenceLostError(
                "MetaKB sync Redis lease lost; stopping cooperative work"
            )
