"""Stream plain-language narration for thought-process steps (same UX as phase1)."""

from __future__ import annotations

import logging

from nlsql.agent_core.reasoning import stream_reasoning
from nlsql.sse_contract import lookup_node_meta

_log = logging.getLogger("nlsql.step_narration")


async def narrate_step(node: str, message: str) -> None:
    """Emit word-chunked reasoning_token events for one pipeline step."""
    text = (message or "").strip()
    if not text or text.startswith(("{", "[", "`")):
        return
    _title, phase, _icon = lookup_node_meta(node)
    try:
        await stream_reasoning(node, phase, text)
    except RuntimeError as exc:
        # Unit tests invoke nodes outside a LangGraph run; SSE still gets message on complete.
        if "parent run" in str(exc).lower():
            _log.debug("[step_narration] skipped stream (no graph run) node=%s", node)
            return
        raise
