"""Schema-agnostic structural gap hints for explorer turn prompts (E0)."""

from __future__ import annotations

from typing import Iterable

from simple_nlsql.schema_explorer.contracts import EvidenceNotebook
from simple_nlsql.schema_explorer.merge import MergeState, stem_matches_table
from simple_nlsql.schema_explorer.unread_candidates import UnreadCandidate


def format_structural_gap_nudge(
    notebook: EvidenceNotebook,
    *,
    effective_tables: Iterable[str],
    unread_candidates: list[UnreadCandidate],
    merge_state: MergeState | None = None,
) -> list[str]:
    """Return gap lines using only catalog structure — no English domain wordlists."""
    gaps: list[str] = []
    effective_list = sorted({str(name) for name in effective_tables if str(name).strip()})
    read_tables = set(notebook.observed_catalog.keys())

    if not read_tables:
        if effective_list:
            preview = ", ".join(effective_list[:5])
            gaps.append(
                "No tables read yet — search_schema tokens from the question, then read_schema "
                f"one authorized index table ({preview})."
            )
        else:
            gaps.append(
                "No tables read yet — search_schema and read_schema an authorized table."
            )
        return gaps

    search_hit_unread = [
        item.table
        for item in unread_candidates
        if item.reason == "search_hit" and item.table not in read_tables
    ]
    if search_hit_unread:
        preview = ", ".join(search_hit_unread[:3])
        gaps.append(f"Unread search hits — read_schema to verify: {preview}")

    effective_set = set(effective_list)
    dangling_targets: dict[str, list[str]] = {}
    for fact in notebook.dangling_keys:
        if fact.table not in read_tables:
            continue
        for table_name in effective_set:
            if table_name in read_tables:
                continue
            if stem_matches_table(fact.stem, table_name):
                dangling_targets.setdefault(table_name, []).append(
                    f"{fact.table}.{fact.column}"
                )

    for table_name, refs in sorted(dangling_targets.items())[:3]:
        gaps.append(
            f"Dangling key {refs[0]} may reference unread table {table_name} — "
            "search_schema the key stem and read_schema the candidate."
        )

    if len(read_tables) >= 2:
        validated = [edge for edge in notebook.relationships if edge.status == "validated"]
        if not validated:
            gaps.append(
                "Multiple tables read but no validated join — inspect FK columns on both "
                "CREATE blocks before emit_grounded_evidence."
            )

    if merge_state is not None and merge_state.grounded_evidence is None:
        gaps.append(
            "When entity, measure, and join path are evidenced from read CREATE blocks, "
            "call emit_grounded_evidence before stopping."
        )

    return gaps
