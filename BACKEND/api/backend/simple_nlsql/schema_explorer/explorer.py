"""create_agent factory for the schema explorer ReAct loop (Phase 3)."""

from __future__ import annotations

from langchain.agents import create_agent
from langchain.agents.middleware import ModelCallLimitMiddleware, ToolRetryMiddleware

from services.llm_provider import get_llm_reasoning
from simple_nlsql.schema_explorer.agent_tools import (
    ask_clarification,
    emit_grounded_evidence,
    read_schema,
    search_schema,
)
from simple_nlsql.schema_explorer.contracts import ExplorerBudgets
from simple_nlsql.schema_explorer.middleware.fingerprint import FingerprintMiddleware
from simple_nlsql.schema_explorer.middleware.gain import InformationGainMiddleware
from simple_nlsql.schema_explorer.middleware.phase_model import PhaseAndModelMiddleware
from simple_nlsql.schema_explorer.middleware.scratchpad_merge import ScratchpadMergeMiddleware
from simple_nlsql.schema_explorer.middleware.tool_budget import ToolBudgetMiddleware
from simple_nlsql.schema_explorer.prompts import EXPLORER_SYSTEM
from simple_nlsql.schema_explorer.state import ExplorerContext, ExplorerState


def build_explorer_agent(*, budgets: ExplorerBudgets | None = None):
    """Return a compiled create_agent graph for the explorer inner loop."""
    limits = budgets or ExplorerBudgets()
    return create_agent(
        model=get_llm_reasoning(),
        tools=[search_schema, read_schema, emit_grounded_evidence, ask_clarification],
        system_prompt=EXPLORER_SYSTEM,
        state_schema=ExplorerState,
        context_schema=ExplorerContext,
        middleware=[
            ToolRetryMiddleware(max_retries=1, retry_on=(OSError, TimeoutError)),
            ModelCallLimitMiddleware(run_limit=limits.max_model_calls, exit_behavior="end"),
            FingerprintMiddleware(),
            ToolBudgetMiddleware(),
            ScratchpadMergeMiddleware(),
            InformationGainMiddleware(),
            PhaseAndModelMiddleware(),
        ],
        name="schema_explorer",
    )
