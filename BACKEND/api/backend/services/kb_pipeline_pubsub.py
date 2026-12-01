"""
KB Pipeline Redis Pub/Sub Bridge
=================================
Provides the publish / subscribe helpers that allow a Celery worker running the
LangGraph KB pipeline to stream live progress events back to an API container
that is serving an SSE response.

Architecture
------------
  Worker  ──PUBLISH──▶ Redis channel  ──SUBSCRIBE──▶ API  ──SSE──▶ Browser
           ──RPUSH───▶ Redis list     (for late-join replay)

Channel name : kb_pipeline:{company_code}
Replay list  : kb_pipeline_events:{company_code}   (TTL: 24 h)

Each event is a JSON object.  Terminal events carry  "event": "done"  or
"event": "error".  The subscriber breaks out of its loop when it sees either.
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, AsyncGenerator, Dict

logger = logging.getLogger(__name__)

_CHANNEL_PREFIX = "kb_pipeline:"
_EVENTS_LIST_PREFIX = "kb_pipeline_events:"
_EVENTS_TTL_SECONDS = 86_400  # 24 hours


def _channel(company_code: str) -> str:
    return f"{_CHANNEL_PREFIX}{company_code}"


def _events_list_key(company_code: str) -> str:
    return f"{_EVENTS_LIST_PREFIX}{company_code}"


async def publish_kb_event(
    redis_client: Any,
    company_code: str,
    event: Dict[str, Any],
) -> None:
    """Publish one progress event.  Fire-and-forget safe — exceptions are logged."""
    if redis_client is None:
        return
    try:
        payload = json.dumps(event, default=str)
        channel = _channel(company_code)
        events_key = _events_list_key(company_code)
        # Publish for live subscribers + append to replay list atomically.
        async with redis_client.pipeline(transaction=False) as pipe:
            pipe.publish(channel, payload)
            pipe.rpush(events_key, payload)
            pipe.expire(events_key, _EVENTS_TTL_SECONDS)
            await pipe.execute()
    except Exception:
        logger.exception(
            "kb_pipeline_pubsub: failed to publish event for company=%s", company_code
        )


async def get_past_kb_events(
    redis_client: Any,
    company_code: str,
) -> list[Dict[str, Any]]:
    """Return all replayed events stored in the Redis list (newest first is preserved order)."""
    if redis_client is None:
        return []
    try:
        raw: list[bytes] = await redis_client.lrange(_events_list_key(company_code), 0, -1)
        return [json.loads(r) for r in raw]
    except Exception:
        logger.warning(
            "kb_pipeline_pubsub: failed to fetch past events for company=%s", company_code
        )
        return []


async def clear_kb_events(redis_client: Any, company_code: str) -> None:
    """Delete the replay list so a fresh pipeline run starts clean."""
    if redis_client is None:
        return
    try:
        await redis_client.delete(_events_list_key(company_code))
    except Exception:
        logger.warning(
            "kb_pipeline_pubsub: failed to clear event list for company=%s", company_code
        )


async def subscribe_kb_events(
    redis_client: Any,
    company_code: str,
) -> AsyncGenerator[Dict[str, Any], None]:
    """
    Async generator that yields progress events from the Redis pub/sub channel.

    Exits only when the worker emits a terminal event ("done" / "error") or
    when the caller cancels the generator. The 20s ``get_message`` keepalive
    keeps proxies happy between events, so no outer wall-clock cap is needed —
    legitimate KB runs on large datasets can exceed any fixed deadline.
    """
    if redis_client is None:
        logger.warning(
            "kb_pipeline_pubsub: no Redis client — cannot subscribe for company=%s",
            company_code,
        )
        return

    pubsub = redis_client.pubsub()
    channel = _channel(company_code)
    await pubsub.subscribe(channel)

    try:
        while True:
            raw_message = await pubsub.get_message(
                ignore_subscribe_messages=True, timeout=20.0
            )
            if raw_message is None:
                # 20s of silence — yield keepalive so the SSE connection survives proxy timeouts
                yield {"event": "keepalive"}
                continue
            if raw_message.get("type") != "message":
                continue
            try:
                event: Dict[str, Any] = json.loads(raw_message["data"])
            except (json.JSONDecodeError, TypeError):
                continue

            yield event

            if event.get("event") in ("done", "error", "cancelled"):
                break
    except asyncio.CancelledError:
        # Propagate so callers (e.g. SSE generators) see cancellation cleanly.
        raise
    finally:
        try:
            await pubsub.unsubscribe(channel)
            await pubsub.aclose()
        except Exception:
            pass
