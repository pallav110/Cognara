"""Legacy shim — kept for backwards compatibility.

The validator node now lives in `nlsql.agent_core.nodes.validator`. Older tests
and code that import `self_evaluator_node` from this module continue to work.
"""
from nlsql.agent_core.nodes.validator import (  # noqa: F401
    validator_node as self_evaluator_node,
    MAX_REPLAN_FROM_UNABLE,
    MAX_SQL_RETRIES,
    _find_ungrounded_columns,
)

__all__ = [
    "self_evaluator_node",
    "MAX_REPLAN_FROM_UNABLE",
    "MAX_SQL_RETRIES",
    "_find_ungrounded_columns",
]
