"""
Governance Utility Helpers for the KB Pipeline.

Provides deterministic identity generation, canonical JSON serialization,
schema hashing, and safe JSON dump/load functions.
"""

from datetime import datetime, timezone
import hashlib
import json
import re
from typing import Any, Optional

# Column names with these need a hashed segment (Issue 5 — safe record_key round-trip).
_UNSAFE_COLUMN_KEY_SEGMENT = re.compile(r"[:[\]'\"\\]")
_MAX_PLAIN_COLUMN_SEGMENT_LEN = 120


def utcnow() -> datetime:
    """Return current UTC time as timezone-aware datetime."""
    return datetime.now(timezone.utc)


def canonical_json(data: Any) -> str:
    """
    Serialize data to a deterministic, compact JSON string.
    Keys are sorted and separators use compact formatting.
    """
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def compute_schema_fingerprint(schema_snapshot: Any) -> str:
    """
    Compute a SHA-256 fingerprint for a schema snapshot.
    Accepts a dict/list or already serialized canonical string.
    """
    if isinstance(schema_snapshot, str):
        raw_bytes = schema_snapshot.encode("utf-8")
    else:
        raw_bytes = canonical_json(schema_snapshot).encode("utf-8")
    return hashlib.sha256(raw_bytes).hexdigest()


def canon_ident(ident: str | None) -> str:
    """Normalize a database identifier (table/column name) for identity generation."""
    if not ident:
        return ""
    return ident.strip().lower()


def generate_claim_id(doc_hash: str | None, locator: dict[str, Any] | None, claim_type: str, subject_key: str) -> str:
    """
    Generate a deterministic claim_id from content rather than extraction order.
    """
    material = {
        "doc_hash": doc_hash or "",
        "locator": locator or {},
        "claim_type": claim_type,
        "subject_key": subject_key,
    }
    raw = canonical_json(material).encode("utf-8")
    digest = hashlib.sha256(raw).hexdigest()[:32]
    return f"clm_{digest}"


def column_record_key_segment(column: str) -> str:
    """
    Last segment of entity:column:{table}:{segment}.
    Uses a stable hash when the raw column name is not safe in colon-delimited keys.
    """
    raw = (column or "").strip()
    if not raw:
        return ""
    if _UNSAFE_COLUMN_KEY_SEGMENT.search(raw) or len(raw) > _MAX_PLAIN_COLUMN_SEGMENT_LEN:
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
        return f"h_{digest}"
    return canon_ident(raw)


def resolve_entity_record_key(
    entity_type: str | None,
    table_name: str | None,
    column_name: str | None = None,
    *,
    fallback: str | None = None,
) -> str:
    """Canonical entity record_key from stored identity fields (staging, review, submit)."""
    et = canon_ident(entity_type or "")
    table = (table_name or "").strip()
    if et == "column" and table and column_name:
        return generate_entity_key("column", table, column_name)
    if et == "table" and table:
        return generate_entity_key("table", table)
    return (fallback or "").strip()


def generate_entity_key(entity_type: str, table: str, column: str | None = None) -> str:
    """
    Generate deterministic logical record_key for entities.
    e.g. entity:table:orders or entity:column:orders:customer_id
    """
    base = f"entity:{canon_ident(entity_type)}:{canon_ident(table)}"
    if column is not None and str(column).strip():
        base += f":{column_record_key_segment(str(column))}"
    return base


def generate_relationship_key(
    left_table: str,
    left_columns: list[str] | str,
    right_table: str,
    right_columns: list[str] | str,
    predicate_template: str | None = None,
    companion_predicates: list[str] | None = None,
) -> str:
    """
    Generate deterministic logical record_key for relationships.
    """
    l_cols = [canon_ident(c) for c in (left_columns if isinstance(left_columns, list) else [left_columns])]
    r_cols = [canon_ident(c) for c in (right_columns if isinstance(right_columns, list) else [right_columns])]

    material = {
        "left_table": canon_ident(left_table),
        "left_columns": l_cols,
        "right_table": canon_ident(right_table),
        "right_columns": r_cols,
        "predicate": predicate_template or "",
        "companions": companion_predicates or [],
    }
    raw = canonical_json(material).encode("utf-8")
    digest = hashlib.sha256(raw).hexdigest()[:32]
    return f"rel_{digest}"


def generate_rule_key(rule_type: str, rule_name: str, target_table: str | None = None, target_column: str | None = None) -> str:
    """
    Generate deterministic logical record_key for rules/metrics/KPIs/business logic.

    Table and column slots distinguish same-named flows and roles bound to
    different schema objects. Omit them only when the rule is truly global.
    """
    t_tbl = canon_ident(target_table) if target_table else "-"
    t_col = canon_ident(target_column) if target_column else "-"
    r_name = canon_ident(rule_name)
    return f"rule:{canon_ident(rule_type)}:{r_name}:{t_tbl}:{t_col}"


def safe_json_dumps(data: Any) -> str | None:
    """Safely dump data to JSON string. Returns None if data is None."""
    if data is None:
        return None
    if isinstance(data, str):
        return data
    return json.dumps(data, ensure_ascii=False)


def safe_json_loads(data: str | None, default: Any = None) -> Any:
    """Safely load JSON string. Tolerates NULL / empty / invalid strings."""
    if not data:
        return default if default is not None else None
    if not isinstance(data, str):
        return data
    try:
        return json.loads(data)
    except (json.JSONDecodeError, TypeError):
        return default if default is not None else None
