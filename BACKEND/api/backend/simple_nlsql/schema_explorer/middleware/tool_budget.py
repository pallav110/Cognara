"""Tool budget middleware — caps without killing the agent (Phase 3)."""

from __future__ import annotations

from typing import Any

from langchain.agents.middleware.types import AgentMiddleware
from langchain.tools.tool_node import ToolCallRequest
from langchain_core.messages import ToolMessage

from simple_nlsql.schema_explorer.state import ExplorerContext, ExplorerState


def _mark_zero_gain_streak(request: ToolCallRequest) -> None:
    if isinstance(request.state, dict):
        request.state["last_information_gain"] = 0


def _budget_block(request: ToolCallRequest) -> ToolMessage | None:
    tool_name = request.tool_call["name"]
    args = dict(request.tool_call.get("args") or {})
    ctx = request.runtime.context
    if not isinstance(ctx, ExplorerContext):
        return None

    budgets = ctx.budgets
    observed = len(ctx.tool_context.observed_tables)

    if tool_name == "search_schema":
        if ctx.search_call_count >= budgets.max_search_calls:
            _mark_zero_gain_streak(request)
            return ToolBudgetMiddleware._budget_message(
                request,
                "search_budget_exhausted",
                "search_schema budget exhausted; read a table or stop.",
            )
    elif tool_name == "read_schema":
        if ctx.read_call_count >= budgets.max_read_calls:
            _mark_zero_gain_streak(request)
            return ToolBudgetMiddleware._budget_message(
                request,
                "read_budget_exhausted",
                "read_schema budget exhausted; stop or proceed with evidence collected.",
            )
        table = str(args.get("table") or "").strip()
        if table and table not in ctx.tool_context.observed_tables and observed >= budgets.max_observed_tables:
            _mark_zero_gain_streak(request)
            return ToolBudgetMiddleware._budget_message(
                request,
                "observed_table_cap",
                f"Observed table cap ({budgets.max_observed_tables}) reached.",
            )
    return None


def _budget_record(request: ToolCallRequest) -> None:
    ctx = request.runtime.context
    if not isinstance(ctx, ExplorerContext):
        return
    tool_name = request.tool_call["name"]
    if tool_name == "search_schema":
        ctx.search_call_count += 1
    elif tool_name == "read_schema":
        ctx.read_call_count += 1


class ToolBudgetMiddleware(AgentMiddleware[ExplorerState, ExplorerContext]):
    """Enforce search/read/parallel/observed-table caps via ToolMessage — never jump_to end."""

    state_schema = ExplorerState

    def wrap_tool_call(
        self,
        request: ToolCallRequest,
        handler,
    ) -> ToolMessage | Any:
        blocked = _budget_block(request)
        if blocked is not None:
            return blocked
        result = handler(request)
        _budget_record(request)
        return result

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler,
    ) -> ToolMessage | Any:
        blocked = _budget_block(request)
        if blocked is not None:
            return blocked
        result = await handler(request)
        _budget_record(request)
        return result

    @staticmethod
    def _budget_message(request: ToolCallRequest, error_code: str, message: str) -> ToolMessage:
        return ToolMessage(
            content=f'{{"ok": false, "error_code": "{error_code}", "message": {message!r}}}',
            tool_call_id=request.tool_call["id"],
            name=request.tool_call["name"],
        )
