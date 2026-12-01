"""Fresh-query reset defaults for fallback / explorer state fields."""

from __future__ import annotations

from typing import Any


def fresh_query_fallback_defaults(
    *,
    effective_tables: list[str],
    available_tables: list[str] | None = None,
    db_type: str,
    sql_dialect: str,
) -> dict[str, Any]:
    """Return fallback/explorer fields reset on every fresh nlsql query."""
    catalog = list(available_tables) if available_tables is not None else list(effective_tables)
    return {
        "effective_tables": list(effective_tables),
        "available_tables": catalog,
        "db_type": db_type,
        "sql_dialect": sql_dialect,
        "explorer_question": "",
        "snapshot_id": "",
        "catalog_source": "",
        "metakb_catalog_id": None,
        "metakb_generation": None,
        "metakb_snapshot_fingerprint": None,
        "metakb_scope_fingerprint": None,
        "metakb_omissions": [],
        "schema_explorer_result": {},
        "explorer_outcome": "",
        "join_execution_policy": "",
        "sql_pack": "",
        "schema_explorer_blocked": False,
        "schema_explorer_blocked_message": "",
        "explorer_rerun": False,
        "explorer_required_reads": [],
        "grain_reexplore": False,
        "candidate_grains": [],
        "active_grain_index": 0,
        "tried_grains": [],
        "best_result_snapshot": {},
        "reflection_strategy": "",
        "fallback_attempted": False,
        "fallback_source": "",
        "fallback_trace": {},
        "skip_join_guardrail": False,
        "kb_embedding_unavailable": False,
        "direct_simple_nlsql_fallback": False,
    }
