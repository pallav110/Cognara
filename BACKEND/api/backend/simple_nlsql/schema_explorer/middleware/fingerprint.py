"""Fingerprint middleware — deny duplicate tool calls (Phase 3)."""

from __future__ import annotations

from typing import Any

from langchain.agents.middleware.types import AgentMiddleware
from langchain.tools.tool_node import ToolCallRequest
from langchain_core.messages import ToolMessage

from simple_nlsql.schema_explorer.fingerprints import duplicate_search_message, tool_action_fingerprint
from simple_nlsql.schema_explorer.state import ExplorerContext, ExplorerState


def _fingerprint_intercept(request: ToolCallRequest) -> ToolMessage | None:
    tool_name = request.tool_call["name"]
    if tool_name == "emit_grounded_evidence":
        return None
    args = dict(request.tool_call.get("args") or {})
    ctx = request.runtime.context
    if not isinstance(ctx, ExplorerContext):
        return None

    snapshot_id = ctx.tool_context.snapshot_id
    fingerprint = tool_action_fingerprint(tool_name, args, snapshot_id)

    if fingerprint in ctx.action_fingerprints:
        message = duplicate_search_message() if tool_name == "search_schema" else (
            f"already called {tool_name} with the same arguments; try something else."
        )
        if isinstance(request.state, dict):
            request.state["last_information_gain"] = 0
        return ToolMessage(
            content=f'{{"ok": false, "error_code": "duplicate_action", "message": {message!r}}}',
            tool_call_id=request.tool_call["id"],
            name=tool_name,
        )
    return None


def _fingerprint_record(request: ToolCallRequest) -> None:
    ctx = request.runtime.context
    if not isinstance(ctx, ExplorerContext):
        return
    tool_name = request.tool_call["name"]
    if tool_name == "emit_grounded_evidence":
        return
    args = dict(request.tool_call.get("args") or {})
    if tool_name == "search_schema":
        pattern = str(args.get("pattern") or "").strip()
        if pattern and pattern not in ctx.search_patterns_used:
            ctx.search_patterns_used.append(pattern)
    snapshot_id = ctx.tool_context.snapshot_id
    ctx.action_fingerprints.add(tool_action_fingerprint(tool_name, args, snapshot_id))


class FingerprintMiddleware(AgentMiddleware[ExplorerState, ExplorerContext]):
    """Block duplicate (tool, normalized_args, snapshot_id) calls."""

    state_schema = ExplorerState

    def wrap_tool_call(
        self,
        request: ToolCallRequest,
        handler,
    ) -> ToolMessage | Any:
        blocked = _fingerprint_intercept(request)
        if blocked is not None:
            return blocked
        result = handler(request)
        _fingerprint_record(request)
        return result

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler,
    ) -> ToolMessage | Any:
        blocked = _fingerprint_intercept(request)
        if blocked is not None:
            return blocked
        result = await handler(request)
        _fingerprint_record(request)
        return result
