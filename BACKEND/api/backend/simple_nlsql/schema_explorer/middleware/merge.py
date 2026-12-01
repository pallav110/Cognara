"""MERGE integration helpers for Phase 3 middleware (core logic in merge.py)."""

from __future__ import annotations

from typing import Iterable, Optional

from simple_nlsql.schema_explorer.completeness import compute_slot_coverage
from simple_nlsql.schema_explorer.contracts import (
    Hypothesis,
    MergeResult,
    ReadResponse,
    SearchResponse,
)
from simple_nlsql.schema_explorer.merge import MergeState, merge_tool_result, new_merge_state
from simple_nlsql.schema_explorer.relationships import apply_validation_to_state


def apply_merge_after_tool(
    state: MergeState,
    tool_name: str,
    response: SearchResponse | ReadResponse,
    *,
    table_index: dict,
    effective_tables: Iterable[str],
    structured_intent: dict | None = None,
    hypotheses: Optional[Iterable[Hypothesis]] = None,
    tool_context=None,
    question: str = "",
) -> MergeResult:
    """Run MERGE + relationship validation + slot coverage after one tool call."""
    result = merge_tool_result(
        state,
        tool_name,
        response,
        table_index=table_index,
        hypotheses=hypotheses,
    )
    notebook = apply_validation_to_state(
        state,
        effective_tables=effective_tables,
        table_index=table_index,
    )
    slot_coverage = compute_slot_coverage(notebook, structured_intent=structured_intent)
    return MergeResult(
        notebook=notebook,
        information_gain=result.information_gain,
        streak_eligible=result.streak_eligible,
        slot_coverage=slot_coverage,
    )


__all__ = [
    "MergeState",
    "apply_merge_after_tool",
    "new_merge_state",
]
