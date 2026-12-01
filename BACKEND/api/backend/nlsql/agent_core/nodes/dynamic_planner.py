"""Legacy shim — kept for backwards compatibility.

Intent analysis now lives in `nlsql.agent_core.nodes.intent_analyzer` and tool
planning lives in `nlsql.agent_core.nodes.planner`. Older code / tests that import
`dynamic_planner_node` are routed to the new `planner_node` (which now expects
the intent_analyzer to have populated structured_intent + intent_classification
upstream). Callers running the planner in isolation should prefer the new
explicit nodes.
"""
from nlsql.agent_core.nodes.planner import (  # noqa: F401
    planner_node as dynamic_planner_node,
    MAX_PLAN_STEPS,
)

__all__ = [
    "dynamic_planner_node",
    "MAX_PLAN_STEPS",
]
