"""Fingerprints for sampled categorical / entity values (EV-RET-10).

Used to detect data-only changes when schema + documents are unchanged, and to
skip redundant Qdrant writes when a refresh samples the same set again.
"""
from __future__ import annotations

import hashlib
from collections import defaultdict
from typing import Any, Dict, Iterable, List, Mapping


VALUE_SAMPLING_META_KEY = "_value_sampling"


def compute_values_fingerprint(entries: Iterable[Mapping[str, Any]]) -> str:
    """Stable SHA-256 over sorted table|column|value triples."""
    parts = sorted(
        f"{e.get('table', '')}|{e.get('column', '')}|{e.get('value', '')}"
        for e in entries
    )
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()


def compute_table_fingerprints(entries: Iterable[Mapping[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """Per-table fingerprint + distinct-value count."""
    by_table: Dict[str, List[Mapping[str, Any]]] = defaultdict(list)
    for e in entries:
        table = str(e.get("table") or "")
        if table:
            by_table[table].append(e)
    return {
        table: {
            "fingerprint": compute_values_fingerprint(rows),
            "count": len(rows),
        }
        for table, rows in by_table.items()
    }


def compute_column_fingerprints(entries: Iterable[Mapping[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """Per table.column fingerprint + count (for Qdrant point payloads)."""
    by_col: Dict[str, List[Mapping[str, Any]]] = defaultdict(list)
    for e in entries:
        table = str(e.get("table") or "")
        column = str(e.get("column") or "")
        if table and column:
            by_col[f"{table}.{column}"].append(e)
    return {
        key: {
            "fingerprint": compute_values_fingerprint(rows),
            "count": len(rows),
        }
        for key, rows in by_col.items()
    }


def tables_with_changed_fingerprints(
    current: Mapping[str, Mapping[str, Any]],
    previous: Mapping[str, Mapping[str, Any]] | None,
) -> List[str]:
    """Tables whose fingerprint differs from the last stored sampling meta."""
    prev = previous or {}
    changed: List[str] = []
    for table, meta in current.items():
        prev_fp = (prev.get(table) or {}).get("fingerprint")
        if prev_fp != meta.get("fingerprint"):
            changed.append(table)
    for table in prev:
        if table not in current:
            changed.append(table)
    return sorted(set(changed))
