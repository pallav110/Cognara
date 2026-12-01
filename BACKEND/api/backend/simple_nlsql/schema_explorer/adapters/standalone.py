"""Map ExplorerResult → grounded_tables / column_context for post_graph reuse."""

from __future__ import annotations

from simple_nlsql.schema_explorer.adapters.join_validation import (
    approved_join_paths_from_explorer,
)
from simple_nlsql.schema_explorer.contracts import ExplorerResult, JoinExecutionPolicy


def map_explorer_result_to_state(
    result: ExplorerResult,
    *,
    effective_tables: list[str],
    join_execution_policy: JoinExecutionPolicy | str = "strict",
) -> dict:
    """Populate validator/executer fields from tables the explorer READ."""
    grounded_tables = sorted(result.observed_catalog.keys())
    column_context: dict[str, list[str]] = {}
    for table_name, observed in result.observed_catalog.items():
        column_context[table_name] = [col.name for col in observed.columns]

    allowed = sorted({str(name) for name in effective_tables if str(name).strip()})
    join_conditions, join_proofs = approved_join_paths_from_explorer(
        result,
        effective_tables=allowed,
        join_execution_policy=join_execution_policy,
    )

    return {
        "grounded_tables": grounded_tables,
        "column_context": column_context,
        "available_tables": allowed,
        "join_conditions": join_conditions,
        "join_proofs": join_proofs,
        "assembled_context": "",
        "schema_commitments": [],
        "skip_join_guardrail": False,
        "explorer_outcome": result.outcome,
        "schema_explorer_result": result.model_dump(),
    }
