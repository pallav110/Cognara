"""Wire SEMANTIC_LAYER phases 1–5 into the supervisor /new-nl-sql path."""
from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

from nlsql.commitment.types import SchemaCandidate

_NO_DDL_RE = re.compile(r"^--\s+\S+\s+\(no DDL", re.IGNORECASE)


def is_cruft_kb_row(row: Mapping[str, Any]) -> bool:
    return bool(row.get("is_cruft") or row.get("iscruft"))


def filter_cruft_kb_rows(
    rows: Sequence[Mapping[str, Any]],
) -> tuple[list[dict[str, Any]], list[str]]:
    """Phase 5 — drop framework/internal tables from KB retrieval rows."""
    kept: list[dict[str, Any]] = []
    excluded: list[str] = []
    for raw in rows:
        row = dict(raw)
        if is_cruft_kb_row(row):
            name = str(row.get("table") or "").strip()
            if name:
                excluded.append(name)
            continue
        kept.append(row)
    return kept, excluded


def filter_cruft_candidates(
    candidates: Sequence[SchemaCandidate],
) -> tuple[list[SchemaCandidate], list[str]]:
    kept: list[SchemaCandidate] = []
    excluded: list[str] = []
    for candidate in candidates:
        if candidate.is_cruft:
            excluded.append(candidate.table)
            continue
        kept.append(candidate)
    return kept, excluded


def _table_key(table: str) -> str:
    return (table or "").strip().lower()


def _kb_column_dicts(
    kb_columns: Sequence[Any],
    tables: Sequence[str],
) -> list[dict[str, Any]]:
    allowed = {_table_key(t) for t in tables}
    out: list[dict[str, Any]] = []
    for row in kb_columns or ():
        if isinstance(row, Mapping):
            payload = dict(row)
        else:
            payload = {
                "table": getattr(row, "table", None) or row.get("table"),
                "column": getattr(row, "column", None) or row.get("column"),
                "description": getattr(row, "description", None) or row.get("description"),
                "semantic_label": getattr(row, "semantic_label", None) or row.get("semantic_label"),
                "fingerprint": getattr(row, "fingerprint", None) or row.get("fingerprint"),
            }
        table = str(payload.get("table") or "")
        column = str(payload.get("column") or "")
        if not table or not column or _table_key(table) not in allowed:
            continue
        fp = payload.get("fingerprint") or {}
        if not isinstance(fp, dict):
            fp = {}
        out.append({
            "table": table,
            "column": column,
            "description": str(payload.get("description") or "").strip(),
            "semantic_label": str(payload.get("semantic_label") or "").strip(),
            "fingerprint": fp,
            "distinct_count": payload.get("distinct_count") or fp.get("distinct_count"),
            "numeric_range": payload.get("numeric_range") or fp.get("numeric_range"),
            "numeric_avg": payload.get("numeric_avg") or fp.get("numeric_avg"),
            "sample_values": payload.get("sample_values") or fp.get("sample_values"),
        })
    return out


def _schema_to_ddl_string(schema: Any, tables: Sequence[str]) -> str:
    """Normalize legacy per-table schema dicts into one DDL block for rich DDL."""
    if isinstance(schema, str):
        return schema.strip()
    if not isinstance(schema, dict):
        return ""

    parts: list[str] = []
    seen: set[str] = set()
    for table in tables:
        ddl = str(schema.get(table) or "").strip()
        if not ddl or _NO_DDL_RE.match(ddl):
            continue
        if ddl not in seen:
            seen.add(ddl)
            parts.append(ddl)
    if not parts:
        for ddl in schema.values():
            text = str(ddl or "").strip()
            if text and text not in seen and not _NO_DDL_RE.match(text):
                seen.add(text)
                parts.append(text)
    return "\n\n".join(parts)


def _merge_kb_columns_into_p2(
    columns: Mapping[str, Any],
    kb_columns: Sequence[Mapping[str, Any]],
) -> dict[str, list[dict[str, Any]]]:
    """Merge KB semantic labels and fingerprints into p2_grounded column metadata."""
    merged: dict[str, list[dict[str, Any]]] = {}
    for table, cols in columns.items():
        merged[table] = [
            dict(col) if isinstance(col, Mapping) else {"name": str(col)}
            for col in (cols or [])
        ]

    for kb in kb_columns:
        table = str(kb.get("table") or "")
        col_name = str(kb.get("column") or "")
        if not table or not col_name:
            continue
        row_list = merged.setdefault(table, [])
        target: dict[str, Any] | None = None
        for col in row_list:
            name = str(col.get("name") or col.get("column") or "")
            if name.lower() == col_name.lower():
                target = col
                break
        if target is None:
            target = {"name": col_name, "table": table}
            row_list.append(target)
        if kb.get("semantic_label"):
            target["semantic_label"] = kb["semantic_label"]
        if kb.get("description"):
            target["description"] = kb["description"]
        fp = kb.get("fingerprint")
        if isinstance(fp, dict) and fp:
            target["fingerprint"] = fp
        for field in ("distinct_count", "numeric_range", "numeric_avg", "sample_values"):
            if kb.get(field) is not None:
                target[field] = kb[field]
    return merged


def _join_dicts(kb_joins: Sequence[Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for join in kb_joins or ():
        if isinstance(join, Mapping):
            out.append(dict(join))
            continue
        out.append({
            "left_table": getattr(join, "left_table", None) or join.get("left_table"),
            "right_table": getattr(join, "right_table", None) or join.get("right_table"),
            "left_column": getattr(join, "left_column", None) or join.get("left_column"),
            "right_column": getattr(join, "right_column", None) or join.get("right_column"),
        })
    return out


def _table_profiles(
    tables: Sequence[str],
    candidates: Sequence[SchemaCandidate],
) -> list[dict[str, Any]]:
    by_key = {_table_key(c.table): c for c in candidates if c.table}
    profiles: list[dict[str, Any]] = []
    for table in tables:
        cand = by_key.get(_table_key(table))
        profile: dict[str, Any] = {"table": table}
        if cand is not None:
            profile["entity_type"] = cand.entity_type or ""
            profile["table_type"] = cand.table_type or ""
            profile["business_purpose"] = cand.business_purpose or ""
        profiles.append(profile)
    return profiles


def _count_labeled_columns(columns: Mapping[str, Any]) -> int:
    total = 0
    for table_cols in columns.values():
        if not isinstance(table_cols, list):
            continue
        for col in table_cols:
            if isinstance(col, Mapping) and str(col.get("semantic_label") or "").strip():
                total += 1
    return total


def _count_fingerprinted_columns(columns: Mapping[str, Any]) -> int:
    total = 0
    for table_cols in columns.values():
        if not isinstance(table_cols, list):
            continue
        for col in table_cols:
            if not isinstance(col, Mapping):
                continue
            fp = col.get("fingerprint")
            if isinstance(fp, dict) and fp:
                total += 1
    return total


def compute_semantic_layer_consumption(
    *,
    p2_grounded: Mapping[str, Any],
    candidates: Sequence[SchemaCandidate],
    cruft_excluded: Sequence[str],
    rich_ddl_applied: bool,
) -> dict[str, Any]:
    tables = list(p2_grounded.get("tables") or [])
    columns = p2_grounded.get("columns") or {}
    typed_tables = [
        c for c in candidates
        if c.table in tables and c.entity_type and c.entity_type != "GenericTable"
    ]
    return {
        "phase_1_semantic_labels": _count_labeled_columns(columns),
        "phase_2_fingerprinted_columns": _count_fingerprinted_columns(columns),
        "phase_3_entity_typed_tables": len(typed_tables),
        "phase_4_rich_ddl_applied": bool(rich_ddl_applied),
        "phase_5_cruft_excluded": list(cruft_excluded),
        "grounded_tables": tables,
    }


def apply_semantic_layer_to_p2_grounded(
    p2_grounded: dict[str, Any],
    *,
    candidates: Sequence[SchemaCandidate],
    kb_columns: Sequence[Any],
    kb_joins: Sequence[Any],
    cruft_excluded: Sequence[str] = (),
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Apply Phase 4 rich DDL and attach table metadata for the SQL prompt."""
    from nlsql.agent_core.nodes.context_assembler import format_rich_ddl

    tables = list(p2_grounded.get("tables") or [])
    enriched = dict(p2_grounded)
    rich_applied = False

    col_dicts = _kb_column_dicts(kb_columns, tables)
    if col_dicts:
        enriched["columns"] = _merge_kb_columns_into_p2(
            enriched.get("columns") or {},
            col_dicts,
        )

    profiles = _table_profiles(tables, candidates)
    if profiles:
        enriched["table_metadata"] = profiles

    ddl_text = _schema_to_ddl_string(enriched.get("schema"), tables)
    if tables and ddl_text:
        join_dicts = _join_dicts(kb_joins)
        rich_schema = format_rich_ddl(ddl_text, profiles, col_dicts, join_dicts)
        if rich_schema:
            enriched["schema"] = rich_schema
            rich_applied = True

    enriched["rich_ddl_applied"] = rich_applied
    consumption = compute_semantic_layer_consumption(
        p2_grounded=enriched,
        candidates=candidates,
        cruft_excluded=cruft_excluded,
        rich_ddl_applied=rich_applied,
    )
    return enriched, consumption

