"""Env-driven explorer budgets (parity with inline hybrid schema explorer)."""

from __future__ import annotations

import os

from simple_nlsql.schema_explorer.contracts import ExplorerBudgets


def _int_env(name: str, default: int, minimum: int, maximum: int) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        value = default
    return min(max(value, minimum), maximum)


def explorer_budgets_from_env() -> ExplorerBudgets:
    """Caps from NLSQL_SCHEMA_EXPLORER_MAX_* (defaults 10/20/12/10)."""
    return ExplorerBudgets(
        max_model_calls=_int_env("NLSQL_SCHEMA_EXPLORER_MAX_MODEL_CALLS", 10, 1, 20),
        max_search_calls=_int_env("NLSQL_SCHEMA_EXPLORER_MAX_SEARCH_CALLS", 20, 1, 40),
        max_read_calls=_int_env("NLSQL_SCHEMA_EXPLORER_MAX_READ_CALLS", 12, 1, 25),
        max_observed_tables=_int_env("NLSQL_SCHEMA_EXPLORER_MAX_TABLES", 10, 1, 15),
        discover_force_trace_after=5,
        zero_gain_stop_streak=2,
        recursion_limit=_int_env("NLSQL_SCHEMA_EXPLORER_RECURSION_LIMIT", 40, 10, 70),
        bootstrap_search_count=0,
    )
