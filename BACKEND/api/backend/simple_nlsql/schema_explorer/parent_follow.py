"""Parent-table hint helpers (auto-read disabled; LLM chooses read_schema targets)."""

from __future__ import annotations

from collections import defaultdict
from typing import Iterable

from simple_nlsql.schema_explorer.completeness import _is_metric_column
from simple_nlsql.schema_explorer.contracts import EvidenceNotebook, ReadResponse
from simple_nlsql.schema_explorer.merge import MergeState, stem_matches_table
from simple_nlsql.schema_explorer.snapshot.parse_create import parse_create_table
from simple_nlsql.schema_explorer.tools import ExplorerToolContext


def _snapshot_table_has_metric(tool_context: ExplorerToolContext, table_name: str) -> bool:
    ddl = tool_context.snapshot.read_table_block(table_name)
    if not ddl:
        return False
    try:
        parsed = parse_create_table(ddl)
    except Exception:  # noqa: BLE001
        return False
    return any(_is_metric_column(col.name, col.data_type) for col in parsed.columns)


def find_parent_follow_target(
    notebook: EvidenceNotebook,
    child_table: str,
    effective_tables: Iterable[str],
    *,
    tool_context: ExplorerToolContext | None = None,
) -> str | None:
    """Unread authorized table whose name matches a dangling stem on child_table."""
    read_tables = set(notebook.observed_catalog.keys())
    validated_columns = {
        (edge.left_table, edge.left_column)
        for edge in notebook.relationships
        if edge.status == "validated"
    }

    stem_counts: dict[str, int] = defaultdict(int)
    stem_candidates: dict[str, list[str]] = defaultdict(list)

    for fact in notebook.dangling_keys:
        if fact.table != child_table:
            continue
        if (fact.table, fact.column) in validated_columns:
            continue
        if any(stem_matches_table(fact.stem, table_name) for table_name in read_tables):
            continue
        stem_counts[fact.stem] += 1
        for table_name in effective_tables:
            if table_name in read_tables:
                continue
            if not stem_matches_table(fact.stem, table_name):
                continue
            if tool_context is not None and not _snapshot_table_has_metric(tool_context, table_name):
                continue
            if table_name not in stem_candidates[fact.stem]:
                stem_candidates[fact.stem].append(table_name)

    if not stem_counts:
        return None

    ranked_stems = sorted(stem_counts, key=lambda stem: (-stem_counts[stem], stem))
    for stem in ranked_stems:
        candidates = sorted(stem_candidates.get(stem, []), key=len)
        if candidates:
            return candidates[0]
    return None


def apply_parent_follow_after_read(
    state: MergeState,
    *,
    child_table: str,
    question: str,
    effective_tables: Iterable[str],
    tool_context: ExplorerToolContext,
    table_index: dict,
    structured_intent: dict | None = None,
) -> list[ReadResponse]:
    """Disabled — the explorer LLM must explicitly read_schema parent tables."""
    _ = (
        state,
        child_table,
        question,
        effective_tables,
        tool_context,
        table_index,
        structured_intent,
    )
    return []
