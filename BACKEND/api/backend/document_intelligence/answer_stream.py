"""SSE helpers for POST /connections/{id}/answer/stream."""
from __future__ import annotations

import asyncio
import json
from typing import Any, AsyncGenerator

TYPEWRITER_CHUNK_CHARS = 16
TYPEWRITER_DELAY_S = 0.018


def sse_data(payload: dict[str, Any]) -> str:
    return f"data: {json.dumps(payload, default=str)}\n\n"


def typewriter_chunks(text: str, *, size: int = TYPEWRITER_CHUNK_CHARS) -> list[str]:
    body = text or ""
    if not body:
        return []
    width = max(1, int(size))
    return [body[i : i + width] for i in range(0, len(body), width)]


def thinking_event(node: str, title: str, *, phase: str) -> str:
    return sse_data(
        {
            "type": "thinking",
            "node": node,
            "message": title,
            "title": title,
            "phase": phase,
            "icon": "loader",
            "status": "running",
        }
    )


def token_event(content: str) -> str:
    return sse_data({"type": "token", "content": content})


def reasoning_token_event(content: str, node: str | None = None) -> str:
    payload: dict[str, Any] = {"type": "reasoning_token", "content": content}
    if node:
        payload["node"] = node
    return sse_data(payload)


def final_answer_event(payload: dict[str, Any]) -> str:
    return sse_data({"type": "final_answer", "payload": payload})


def complete_event() -> str:
    return sse_data({"type": "complete"})


async def iter_typewriter(
    text: str,
    *,
    size: int = TYPEWRITER_CHUNK_CHARS,
    delay_s: float = TYPEWRITER_DELAY_S,
) -> AsyncGenerator[str, None]:
    for chunk in typewriter_chunks(text, size=size):
        yield token_event(chunk)
        if delay_s > 0:
            await asyncio.sleep(delay_s)


async def iter_with_heartbeat(
    source: AsyncGenerator[str, None],
    *,
    heartbeat_seconds: float = 8.0,
) -> AsyncGenerator[str, None]:
    iterator = source.__aiter__()
    pending: asyncio.Task | None = None
    yield ": stream-open\n\n"
    try:
        pending = asyncio.create_task(iterator.__anext__())
        while True:
            completed, _ = await asyncio.wait({pending}, timeout=heartbeat_seconds)
            if not completed:
                yield ": keep-alive\n\n"
                continue
            try:
                event = pending.result()
            except StopAsyncIteration:
                return
            pending = None
            yield event
            pending = asyncio.create_task(iterator.__anext__())
    except asyncio.CancelledError:
        return
    finally:
        if pending is not None and not pending.done():
            pending.cancel()
        if pending is not None:
            try:
                await pending
            except (Exception, asyncio.CancelledError):
                pass
        aclose = getattr(iterator, "aclose", None)
        if callable(aclose):
            try:
                await aclose()
            except (Exception, asyncio.CancelledError):
                pass
