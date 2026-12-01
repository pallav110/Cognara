"""MERGE middleware — update evidence notebook after each tool call (Phase 3)."""

from __future__ import annotations

from typing import Any

from langchain.agents.middleware.types import AgentMiddleware
from langchain.tools.tool_node import ToolCallRequest
from langchain_core.messages import ToolMessage

from simple_nlsql.schema_explorer.agent_tools import parse_tool_response
from simple_nlsql.schema_explorer.middleware.merge import apply_merge_after_tool
from simple_nlsql.schema_explorer.state import ExplorerContext, ExplorerState


def _merge_after_tool(request: ToolCallRequest, result: ToolMessage) -> ToolMessage:
    tool_name = request.tool_call["name"]
    ctx = request.runtime.context
    if not isinstance(ctx, ExplorerContext):
        return result

    try:
        response = parse_tool_response(tool_name, result.content)
    except Exception:  # noqa: BLE001
        return result

    if tool_name == "emit_grounded_evidence":
        information_gain = 0
        streak_eligible = False
        if isinstance(response, dict) and response.get("ok"):
            information_gain = 1
            ctx.gain_events += 1
        elif isinstance(response, dict):
            streak_eligible = True

        if isinstance(request.state, dict):
            if information_gain > 0:
                request.state["last_information_gain"] = information_gain
            elif streak_eligible:
                request.state["last_information_gain"] = 0
        return result

    if tool_name == "ask_clarification":
        if isinstance(response, dict) and response.get("ok"):
            question = str(response.get("clarification") or "").strip()
            if question and isinstance(request.state, dict):
                request.state["clarification_question"] = question
        return result

    merge_result = apply_merge_after_tool(
        ctx.merge_state,
        tool_name,
        response,
        table_index=ctx.tool_context.table_index,
        effective_tables=ctx.tool_context.effective_tables,
        structured_intent=ctx.structured_intent,
        tool_context=ctx.tool_context,
        question=ctx.question,
    )
    information_gain = merge_result.information_gain

    if tool_name == "read_schema" and getattr(response, "ok", False):
        ctx.first_read_done = True

    if information_gain > 0:
        ctx.gain_events += 1

    if isinstance(request.state, dict):
        if information_gain > 0:
            request.state["last_information_gain"] = information_gain
        elif merge_result.streak_eligible:
            request.state["last_information_gain"] = 0
        else:
            # Search returned hits but no new tables/columns — exploratory, not a dead end.
            request.state["last_information_gain"] = -1
        if ctx.first_read_done:
            request.state["first_read_done"] = True
    return result


class ScratchpadMergeMiddleware(AgentMiddleware[ExplorerState, ExplorerContext]):
    """Run MERGE + relationship validation after successful tool execution."""

    state_schema = ExplorerState

    def wrap_tool_call(
        self,
        request: ToolCallRequest,
        handler,
    ) -> ToolMessage | Any:
        result = handler(request)
        if isinstance(result, ToolMessage):
            return _merge_after_tool(request, result)
        return result

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler,
    ) -> ToolMessage | Any:
        result = await handler(request)
        if isinstance(result, ToolMessage):
            return _merge_after_tool(request, result)
        return result
