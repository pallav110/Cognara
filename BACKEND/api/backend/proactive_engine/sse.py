"""SSE frames for POST /chat/stream.

Keeps the event types the dashboard already understands (thinking, token,
node_complete, interrupt_request, final_answer, complete, error) and adds:

    route_decision   which sources were picked, by whom, with what scores
    answer_block     typed block: text | citation | analytical
"""
from __future__ import annotations

import json
from typing import Any, Optional

BLOCK_TEXT = "text"
BLOCK_CITATION = "citation"
BLOCK_ANALYTICAL = "analytical"
BLOCK_FIGURE = "figure"

# final_answer.answer_kind
KIND_TEXT = "text"
KIND_CITATION = "citation"
KIND_ANALYTICAL = "analytical"
KIND_MIXED = "mixed"
KIND_CLARIFICATION = "clarification"
KIND_NOT_AVAILABLE = "not_available"


def sse(payload: dict[str, Any]) -> str:
    return f"data: {json.dumps(payload, default=str)}\n\n"


def thinking(node: str, title: str, *, phase: str = "investigation", icon: str = "loader") -> str:
    return sse(
        {
            "type": "thinking",
            "node": node,
            "message": title,
            "title": title,
            "phase": phase,
            "icon": icon,
            "status": "running",
        }
    )


def node_complete(node: str, summary: str, *, phase: str = "investigation") -> str:
    return sse(
        {
            "type": "node_complete",
            "node": node,
            "summary": summary,
            "title": summary,
            "phase": phase,
            "status": "done",
            "icon": "check",
        }
    )


def reasoning_start(node: str, step: str, *, phase: str = "investigation", title: str = "") -> str:
    """Open a reasoning block. The frontend creates a live step for it."""
    payload: dict[str, Any] = {
        "type": "reasoning_start",
        "node": node,
        "step": step,
        "phase": phase,
        "status": "running",
    }
    if title:
        payload["title"] = title
    return sse(payload)


def reasoning_token(node: str, step: str, content: str, *, phase: str = "investigation") -> str:
    """Append text to the open reasoning block for `node`."""
    return sse(
        {
            "type": "reasoning_token",
            "node": node,
            "step": step,
            "content": content,
            "phase": phase,
        }
    )


def reasoning(
    node: str,
    step: str,
    text: str,
    *,
    phase: str = "investigation",
    title: str = "",
) -> list[str]:
    """Convenience: a start frame plus one token frame carrying `text`."""
    body = (text or "").strip()
    if not body:
        return []
    return [
        reasoning_start(node, step, phase=phase, title=title),
        reasoning_token(node, step, body, phase=phase),
    ]


def token(content: str, *, block_id: Optional[str] = None) -> str:
    payload: dict[str, Any] = {"type": "token", "content": content}
    if block_id:
        payload["block_id"] = block_id
    return sse(payload)


def answer_block(block: dict[str, Any]) -> str:
    return sse({"type": "answer_block", **block})


def route_decision(payload: dict[str, Any]) -> str:
    return sse({"type": "route_decision", **payload})


def error(message: str, *, trace_id: str) -> str:
    return sse({"type": "error", "message": message, "trace_id": trace_id})


def complete(*, session_id: int, message_id: Optional[int], trace_id: str) -> str:
    return sse(
        {
            "type": "complete",
            "session_id": session_id,
            "message_id": message_id,
            "trace_id": trace_id,
            "pipeline_summary": {"tables_used": [], "syntax_valid": True},
        }
    )


def source_ref(source: Any) -> dict[str, Any]:
    return {"key": source.key, "name": source.name, "kind": source.kind, "engine": source.engine}
