"""Information gain middleware — pivot and stop on zero-gain streak (Phase 3)."""

from __future__ import annotations

from typing import Any

from langchain.agents.middleware.types import AgentMiddleware, hook_config
from langgraph.runtime import Runtime

from simple_nlsql.schema_explorer.state import ExplorerContext, ExplorerState


class InformationGainMiddleware(AgentMiddleware[ExplorerState, ExplorerContext]):
    """Track zero-gain streak only on errors, duplicate calls, or empty search hits."""

    state_schema = ExplorerState

    @hook_config(can_jump_to=["end"])
    def after_model(self, state: ExplorerState, runtime: Runtime[ExplorerContext]) -> dict[str, Any] | None:
        gain = state.get("last_information_gain")
        if gain is None or int(gain) < 0:
            return None

        streak = int(state.get("zero_gain_streak") or 0)
        budgets = runtime.context.budgets if isinstance(runtime.context, ExplorerContext) else None
        stop_streak = budgets.zero_gain_stop_streak if budgets else 3

        updates: dict[str, Any] = {"last_information_gain": -1}

        if int(gain) > 0:
            updates["zero_gain_streak"] = 0
            updates["pivot_injected"] = False
            return updates

        new_streak = streak + 1
        updates["zero_gain_streak"] = new_streak

        if new_streak >= stop_streak:
            updates["jump_to"] = "end"
            return updates

        if new_streak == stop_streak - 1 and not state.get("pivot_injected"):
            summaries = list(state.get("decision_summaries") or [])
            summaries.append("pivot: zero-gain streak — injected pivot prompt")
            updates["pivot_injected"] = True
            updates["decision_summaries"] = summaries

        return updates

    async def aafter_model(
        self, state: ExplorerState, runtime: Runtime[ExplorerContext]
    ) -> dict[str, Any] | None:
        return self.after_model(state, runtime)
