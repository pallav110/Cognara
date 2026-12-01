"""TRACE-only model selection for the explorer inner loop."""

from __future__ import annotations

from typing import Any

from langchain.agents.middleware.types import AgentMiddleware, ModelCallResult, ModelRequest, hook_config
from langgraph.runtime import Runtime

from services.llm_provider import get_llm_reasoning
from simple_nlsql.schema_explorer.state import ExplorerContext, ExplorerState
from simple_nlsql.schema_explorer.turn_prompt import build_turn_system_prompt


def _prepare_model_request(request: ModelRequest) -> ModelRequest:
    state = request.state
    ctx = request.runtime.context
    question = state.get("question") or (ctx.question if isinstance(ctx, ExplorerContext) else "")
    structured_intent = ctx.structured_intent if isinstance(ctx, ExplorerContext) else None
    merge_state = (
        ctx.merge_state
        if isinstance(ctx, ExplorerContext)
        else None
    )
    search_terms = state.get("search_terms") or []
    search_patterns = (
        list(ctx.search_patterns_used)
        if isinstance(ctx, ExplorerContext)
        else []
    )
    effective_tables = (
        ctx.tool_context.effective_tables
        if isinstance(ctx, ExplorerContext)
        else None
    )

    if isinstance(ctx, ExplorerContext):
        ctx.trace_model_calls += 1

    system_prompt = build_turn_system_prompt(
        phase="TRACE",
        merge_state=merge_state,
        question=str(question),
        search_terms=list(search_terms),
        search_patterns=search_patterns,
        pivot=bool(state.get("pivot_injected")),
        structured_intent=structured_intent,
        effective_tables=effective_tables,
    )

    return request.override(model=get_llm_reasoning(), system_prompt=system_prompt)


class PhaseAndModelMiddleware(AgentMiddleware[ExplorerState, ExplorerContext]):
    """Use Terra reasoning from the first explorer model call."""

    state_schema = ExplorerState

    def wrap_model_call(
        self,
        request: ModelRequest,
        handler,
    ) -> ModelCallResult:
        return handler(_prepare_model_request(request))

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler,
    ) -> ModelCallResult:
        return await handler(_prepare_model_request(request))

    @hook_config(can_jump_to=["end"])
    def after_model(self, state: ExplorerState, runtime: Runtime[ExplorerContext]) -> dict[str, Any] | None:
        count = int(state.get("model_call_count") or 0) + 1
        updates: dict[str, Any] = {"model_call_count": count}
        ctx = runtime.context
        budgets = ctx.budgets if isinstance(ctx, ExplorerContext) else None
        max_calls = budgets.max_model_calls if budgets else 20
        if count >= max_calls:
            updates["budget_exhausted"] = True
            updates["jump_to"] = "end"
        return updates

    async def aafter_model(
        self, state: ExplorerState, runtime: Runtime[ExplorerContext]
    ) -> dict[str, Any] | None:
        return self.after_model(state, runtime)
