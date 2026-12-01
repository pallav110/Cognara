"""Utilities for streaming agent reasoning messages to the SSE layer.

Usage in any async LangGraph node:
    from nlsql.agent_core.reasoning import stream_reasoning
    await stream_reasoning("planner", "planner", "Your long reasoning text here...")

For native model reasoning (OpenAI Responses / Anthropic thinking):
    from nlsql.agent_core.reasoning import emit_reasoning_from_chunk
    async for chunk in llm.astream(messages):
        await emit_reasoning_from_chunk(chunk, node="explorer", step="trace")
"""
from __future__ import annotations

import asyncio
from typing import Any, Iterable

from langchain_core.callbacks.manager import adispatch_custom_event

_CHUNK_SIZE = 4  # words per SSE chunk — tune for streaming speed vs. payload count

_ACTIVE_STREAMS: set[str] = set()


def _stream_key(node: str, step: str) -> str:
    return f"{node}:{step or 'default'}"


def iter_reasoning_text(chunk: Any) -> list[str]:
    """Extract user-visible reasoning text deltas from a streamed LLM chunk."""
    texts: list[str] = []
    seen: set[str] = set()

    def _add(text: str) -> None:
        cleaned = text.strip()
        if not cleaned or cleaned in seen or "encrypted_content" in cleaned:
            return
        seen.add(cleaned)
        texts.append(text)

    blocks = getattr(chunk, "content_blocks", None)
    if blocks:
        for block in blocks:
            if not isinstance(block, dict) or block.get("type") != "reasoning":
                continue
            text = (
                block.get("reasoning")
                or block.get("text")
                or block.get("summary")
                or ""
            )
            if text:
                _add(str(text))

    if texts:
        return texts

    additional = getattr(chunk, "additional_kwargs", None) or {}
    reasoning = additional.get("reasoning")
    if isinstance(reasoning, dict):
        summary = reasoning.get("summary")
        if isinstance(summary, str) and summary.strip():
            _add(summary.strip())
        elif isinstance(summary, list):
            for part in summary:
                if isinstance(part, dict):
                    text = part.get("text") or part.get("summary") or ""
                    if text:
                        _add(str(text))
                elif isinstance(part, str) and part.strip():
                    _add(part.strip())

    content = getattr(chunk, "content", None)
    if isinstance(content, list):
        for block in content:
            if not isinstance(block, dict):
                continue
            block_type = block.get("type")
            if block_type in {"reasoning", "thinking"}:
                text = block.get("reasoning") or block.get("thinking") or block.get("text") or ""
                if text:
                    _add(str(text))

    return texts


def reasoning_sse_events(
    chunk: Any,
    *,
    node: str,
    step: str,
    tracker: set[str] | None = None,
) -> list[dict[str, str]]:
    """Build SSE event dicts for reasoning content in a streamed chunk."""
    active = tracker if tracker is not None else _ACTIVE_STREAMS
    key = _stream_key(node, step)
    events: list[dict[str, str]] = []

    for text in iter_reasoning_text(chunk):
        if not text or "encrypted_content" in text:
            continue
        if key not in active:
            active.add(key)
            events.append({
                "type": "reasoning_start",
                "node": node,
                "step": step,
            })
        events.append({
            "type": "reasoning_token",
            "node": node,
            "step": step,
            "content": text,
        })

    return events


async def emit_reasoning_from_chunk(
    chunk: Any,
    *,
    node: str,
    step: str,
) -> None:
    """Forward native reasoning blocks from an LLM chunk to LangGraph custom events."""
    for event in reasoning_sse_events(chunk, node=node, step=step):
        name = event["type"]
        payload = {k: v for k, v in event.items() if k != "type"}
        await adispatch_custom_event(name, payload)
        await asyncio.sleep(0)


async def close_reasoning_stream(*, node: str, step: str) -> None:
    """Close a reasoning block so the next model call can emit a fresh start."""
    _ACTIVE_STREAMS.discard(_stream_key(node, step))


async def stream_reasoning(node: str, step: str, message: str) -> None:
    """Stream a reasoning message word-chunk-by-word-chunk via LangGraph custom events.

    Emits:
      1. 'reasoning_start' — so the frontend opens a new reasoning block
      2. N × 'reasoning_token' — one per word-chunk, streamed progressively
    """
    await adispatch_custom_event("reasoning_start", {"node": node, "step": step})
    await asyncio.sleep(0)

    words = message.split()
    for i in range(0, len(words), _CHUNK_SIZE):
        chunk_words = words[i : i + _CHUNK_SIZE]
        chunk = " ".join(chunk_words)
        if i + _CHUNK_SIZE < len(words):
            chunk += " "
        await adispatch_custom_event("reasoning_token", {
            "node": node,
            "step": step,
            "content": chunk,
        })
        await asyncio.sleep(0)


async def ainvoke_with_reasoning_stream(
    llm,
    messages: Iterable[dict[str, Any]],
    output_model: type,
    *,
    node: str,
    step: str,
    stream_reasoning: bool = True,
):
    """Invoke a structured-output reasoning LLM, streaming native reasoning when enabled."""
    structured = llm.with_structured_output(output_model)
    if not stream_reasoning:
        return await structured.ainvoke(list(messages))

    result = None
    async for chunk in structured.astream(list(messages)):
        await emit_reasoning_from_chunk(chunk, node=node, step=step)
        if isinstance(chunk, output_model):
            result = chunk
    await close_reasoning_stream(node=node, step=step)
    if result is None:
        result = await structured.ainvoke(list(messages))
    return result
