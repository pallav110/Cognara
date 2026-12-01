from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from typing import Any, Optional

from services.cache import redis_manager


SCHEMA_REFRESH_JOB_TTL_SECONDS = 24 * 60 * 60
SCHEMA_REFRESH_ACTIVE_TTL_SECONDS = 60 * 60


def _job_key(request_id: str) -> str:
    return f"schema_refresh_job:{request_id}"


def _active_key(connection_id: int) -> str:
    return f"schema_refresh_active:{int(connection_id)}"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


async def _client():
    if redis_manager.redis_client is None:
        await redis_manager.connect()
    if redis_manager.redis_client is None:
        raise RuntimeError("Redis is required for schema refresh job state")
    return redis_manager.redis_client


async def create_schema_refresh_job(
    *,
    connection_id: int,
    connection_user_id: int,
    requested_by_user_id: Optional[int] = None,
) -> tuple[dict[str, Any], bool]:
    """Create one queued job per connection, returning an existing active job."""
    client = await _client()
    request_id = f"schema_{uuid.uuid4().hex}"
    acquired = await client.set(
        _active_key(connection_id),
        request_id,
        nx=True,
        ex=SCHEMA_REFRESH_ACTIVE_TTL_SECONDS,
    )
    if not acquired:
        active_raw = await client.get(_active_key(connection_id))
        active_id = (
            active_raw.decode() if isinstance(active_raw, bytes) else str(active_raw or "")
        )
        existing = await get_schema_refresh_job(active_id) if active_id else None
        if existing:
            return existing, False
        await client.delete(_active_key(connection_id))
        return await create_schema_refresh_job(
            connection_id=connection_id,
            connection_user_id=connection_user_id,
            requested_by_user_id=requested_by_user_id,
        )

    now = _now_iso()
    payload = {
        "request_id": request_id,
        "connection_id": int(connection_id),
        "connection_user_id": int(connection_user_id),
        "requested_by_user_id": int(requested_by_user_id or connection_user_id),
        "status": "queued",
        "progress_percent": 0,
        "message": "Schema refresh is queued.",
        "result": None,
        "error": None,
        "created_at": now,
        "started_at": None,
        "completed_at": None,
        "updated_at": now,
    }
    await client.setex(
        _job_key(request_id),
        SCHEMA_REFRESH_JOB_TTL_SECONDS,
        json.dumps(payload, default=str),
    )
    return payload, True


async def get_schema_refresh_job(request_id: str) -> Optional[dict[str, Any]]:
    if not request_id:
        return None
    client = await _client()
    raw = await client.get(_job_key(request_id))
    if not raw:
        return None
    if isinstance(raw, bytes):
        raw = raw.decode()
    return json.loads(raw)


async def update_schema_refresh_job(
    request_id: str,
    *,
    status: str,
    progress_percent: int,
    message: str,
    result: Optional[dict[str, Any]] = None,
    error: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    payload = await get_schema_refresh_job(request_id)
    if payload is None:
        return None
    now = _now_iso()
    payload.update({
        "status": status,
        "progress_percent": max(0, min(100, int(progress_percent))),
        "message": message,
        "result": result,
        "error": error,
        "updated_at": now,
    })
    if status == "running" and not payload.get("started_at"):
        payload["started_at"] = now
    if status in {"completed", "failed", "restricted", "skipped"}:
        payload["completed_at"] = now
    client = await _client()
    await client.setex(
        _job_key(request_id),
        SCHEMA_REFRESH_JOB_TTL_SECONDS,
        json.dumps(payload, default=str),
    )
    return payload


async def release_schema_refresh_job(connection_id: int, request_id: str) -> None:
    """Release only the lock owned by this request."""
    client = await _client()
    key = _active_key(connection_id)
    raw = await client.get(key)
    owner = raw.decode() if isinstance(raw, bytes) else str(raw or "")
    if owner == request_id:
        await client.delete(key)
