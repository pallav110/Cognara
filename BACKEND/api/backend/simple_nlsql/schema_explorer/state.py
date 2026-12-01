"""Explorer agent state and runtime context (Phase 3)."""

from __future__ import annotations

from dataclasses import dataclass, field
try:
    from typing import NotRequired
except ImportError:
    from typing_extensions import NotRequired

from langchain.agents import AgentState
from typing_extensions import Literal

from simple_nlsql.schema_explorer.contracts import ExplorerBudgets, ExplorerPhase
from simple_nlsql.schema_explorer.merge import MergeState
from simple_nlsql.schema_explorer.tools import ExplorerToolContext


class ExplorerState(AgentState):
    """LangChain agent state for the schema explorer ReAct loop."""

    question: NotRequired[str]
    phase: NotRequired[ExplorerPhase]
    search_terms: NotRequired[list[str]]
    action_fingerprints: NotRequired[list[str]]
    zero_gain_streak: NotRequired[int]
    model_call_count: NotRequired[int]
    search_call_count: NotRequired[int]
    read_call_count: NotRequired[int]
    first_read_done: NotRequired[bool]
    bootstrap_done: NotRequired[bool]
    budget_exhausted: NotRequired[bool]
    last_information_gain: NotRequired[int]
    pivot_injected: NotRequired[bool]
    decision_summaries: NotRequired[list[str]]
    phase_switches: NotRequired[int]
    clarification_question: NotRequired[str | None]
    error_message: NotRequired[str | None]


@dataclass
class ExplorerContext:
    """Runtime context passed to create_agent — not visible in tool args."""

    tool_context: ExplorerToolContext
    merge_state: MergeState
    budgets: ExplorerBudgets
    structured_intent: dict | None = None
    question: str = ""
    search_terms: list[str] = field(default_factory=list)
    join_playbook_injected: bool = False
    phase_switched_this_call: bool = False
    action_fingerprints: set[str] = field(default_factory=set)
    search_call_count: int = 0
    read_call_count: int = 0
    first_read_done: bool = False
    bootstrap_done: bool = False
    search_patterns_used: list[str] = field(default_factory=list)
    gain_events: int = 0
    trace_model_calls: int = 0
