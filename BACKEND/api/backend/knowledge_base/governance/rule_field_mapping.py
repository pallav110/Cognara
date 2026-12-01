"""
Map agent universal records onto KBKnowledgeRule columns and final-review proposed_fields.

Agents 4–10 emit rich structureddata (description, sql_hint, stages, etc.). Segment B1
previously copied only a metric-shaped subset into staging columns, so final review
showed nulls even though evidence_json still held the full record.

This module is the single translation layer used by:
  - Segment B1 proposal construction
  - bulk_upsert_rule_proposals / upsert_rule_proposal text hydration
  - build_review_items (column fallback + kind-specific extras)
"""

from __future__ import annotations

from typing import Any, Dict, Optional, Tuple

_METRIC_LIKE_TYPES = {"metric"}
_NULL_HANDLING_TYPES = {"metric"}

_UNSET_TABLE_TOKENS = {"", "unknown", "none", "null", "-"}


def unwrap_structured(record: Any) -> Dict[str, Any]:
    """Return structureddata when present, otherwise the record itself."""
    if not isinstance(record, dict):
        return {}
    sd = record.get("structureddata")
    return sd if isinstance(sd, dict) else record


def _first_text(*values: Any) -> Optional[str]:
    for v in values:
        if v is None:
            continue
        if isinstance(v, str):
            s = v.strip()
            if s:
                return s
        elif isinstance(v, (int, float)) and not isinstance(v, bool):
            return str(v)
    return None


def _first_list_item(value: Any) -> Optional[str]:
    if isinstance(value, str) and value.strip():
        return value.strip()
    if isinstance(value, list):
        for item in value:
            text = _first_text(item)
            if text:
                return text
    return None


def _clip(value: Optional[str], n: int = 255) -> Optional[str]:
    if not value:
        return value
    return value if len(value) <= n else value[:n]


def _normalized_blob(record: Dict[str, Any], sd: Dict[str, Any]) -> Dict[str, Any]:
    norm = record.get("normalized_json")
    if isinstance(norm, dict):
        return norm
    nested = sd.get("normalized_json")
    return nested if isinstance(nested, dict) else {}


def _usable_table(value: Any) -> Optional[str]:
    text = _first_text(value)
    if not text:
        return None
    if text.strip().lower() in _UNSET_TABLE_TOKENS:
        return None
    return text


def extract_text_fields_from_evidence(evidence: Any) -> Tuple[Optional[str], Optional[str]]:
    """Return (description, business_context) from a staged evidence blob."""
    if not isinstance(evidence, dict):
        return None, None
    fields = extract_rule_column_fields(evidence, rule_type="unknown")
    return fields.get("description"), fields.get("business_context")


def extract_rule_column_fields(
    record: Any,
    *,
    rule_type: str,
    fallback_name: str = "unnamed_rule",
) -> Dict[str, Any]:
    """Denormalize an agent record onto KBKnowledgeRule column values."""
    rec = record if isinstance(record, dict) else {}
    sd = unwrap_structured(rec)
    norm = _normalized_blob(rec, sd)

    name = _clip(
        _first_text(
            sd.get("metric_name"),
            sd.get("kpi_name"),
            sd.get("flow_name"),
            sd.get("process_name"),
            sd.get("role_name"),
            sd.get("role"),
            sd.get("rule_name"),
            sd.get("logic_id"),
            sd.get("rule_id"),
            sd.get("name"),
            rec.get("metric_name"),
            rec.get("kpi_name"),
            rec.get("flow_name"),
            rec.get("process_name"),
            rec.get("role"),
            rec.get("rule_name"),
            rec.get("name"),
            rec.get("condition"),
            sd.get("term"),
            norm.get("term"),
            rec.get("term"),
            sd.get("description"),
            fallback_name,
        )
    )

    description = _first_text(
        sd.get("description"),
        rec.get("description"),
        sd.get("definition"),
        norm.get("definition"),
        rec.get("claim_text"),
        rec.get("embeddingtext"),
        rec.get("embedding_text"),
    )

    business_context = _first_text(
        sd.get("business_context"),
        rec.get("business_context"),
        sd.get("organizational_context"),
        rec.get("organizational_context"),
        sd.get("responsibilities"),
        rec.get("responsibilities"),
        sd.get("business_rationale"),
        sd.get("business_impact"),
        rec.get("business_purpose"),
        rec.get("reasoning"),
        sd.get("scope"),
        norm.get("scope"),
        sd.get("enforcement_mechanism"),
    )

    target_table = _usable_table(
        _first_text(
            sd.get("target_table"),
            sd.get("table"),
            sd.get("table_name"),
            sd.get("primary_table"),
            rec.get("target_table"),
            rec.get("table"),
            rec.get("table_name"),
            rec.get("primary_table"),
            None if str(sd.get("table_context") or "").lower() in _UNSET_TABLE_TOKENS else sd.get("table_context"),
            _first_list_item(sd.get("affected_tables")),
        )
    )

    target_column = _first_text(
        sd.get("target_column"),
        sd.get("column"),
        sd.get("column_name"),
        sd.get("output_column"),
        rec.get("target_column"),
        rec.get("column"),
        rec.get("column_name"),
        sd.get("status_column"),
        rec.get("status_column"),
        _first_list_item(sd.get("affected_columns")),
        _first_list_item(sd.get("dependencies")),
    )

    if target_column and "." in str(target_column) and rule_type != "flow_state":
        table_part, col_part = str(target_column).split(".", 1)
        table_part, col_part = table_part.strip(), col_part.strip()
        if col_part:
            if not target_table and _usable_table(table_part):
                target_table = table_part
            target_column = col_part

    formula_sql = _first_text(
        sd.get("formula_sql"),
        sd.get("formula"),
        sd.get("expression"),
        sd.get("sql_fragment"),
        sd.get("sql_case_when"),
        sd.get("sql_hint"),
        rec.get("formula_sql"),
        rec.get("formula"),
        rec.get("expression"),
        rec.get("sql_fragment"),
        rec.get("sql_case_when"),
        rec.get("sql_hint"),
    )
    # target_value is often an English KPI label — only accept when it looks like SQL.
    if not formula_sql:
        from knowledge_base.governance.answer_normalizer import looks_like_sql_formula

        candidate = _first_text(rec.get("target_value"), sd.get("target_value"))
        if candidate and looks_like_sql_formula(candidate):
            formula_sql = candidate

    aggregation = (
        _first_text(sd.get("aggregation"), rec.get("aggregation"))
        if rule_type in _METRIC_LIKE_TYPES
        else None
    )
    null_handling = (
        _first_text(sd.get("null_handling"), rec.get("null_handling"), rec.get("nullhandling"))
        if rule_type in _NULL_HANDLING_TYPES
        else None
    )

    source_claim_ids = rec.get("source_claim_ids") or sd.get("source_claim_ids")
    if not isinstance(source_claim_ids, list):
        source_claim_ids = [source_claim_ids] if source_claim_ids else None

    return {
        "rule_name": name or fallback_name,
        "description": description,
        "business_context": business_context,
        "target_table": _clip(target_table, 128),
        "target_column": _clip(target_column, 128),
        "formula_sql": formula_sql,
        "aggregation": aggregation,
        "null_handling": null_handling,
        "source_claim_ids": source_claim_ids,
    }


def rule_key_scope(mapped: Dict[str, Any]) -> tuple[Optional[str], Optional[str]]:
    """Table/column slots for generate_rule_key.

    Flow status_column is stored as ``table.column`` for display; the key uses
    the bare table and column so two same-named flows on different tables
    do not collapse during bulk upsert.
    """
    table = mapped.get("target_table")
    column = mapped.get("target_column")
    if isinstance(column, str) and "." in column:
        left, right = column.rsplit(".", 1)
        left, right = left.strip(), right.strip()
        if right:
            if not table:
                table = left or table
            column = right
    return table, column


def kind_specific_proposed_fields(rule_type: str, evidence: Any) -> Dict[str, Any]:
    """Extra review fields that do not fit the metric-shaped column set."""
    rec = evidence if isinstance(evidence, dict) else {}
    sd = unwrap_structured(rec)
    norm = _normalized_blob(rec, sd)

    extras: Dict[str, Any] = {}
    if rule_type == "flow_state":
        extras = {
            "stages": sd.get("stages") or rec.get("stages") or [],
            "terminal_states": sd.get("terminal_states") or rec.get("terminal_states") or [],
            "primary_table": sd.get("primary_table") or rec.get("primary_table"),
            "status_column": sd.get("status_column") or rec.get("status_column"),
            "has_schema_binding": sd.get("has_schema_binding"),
        }
    elif rule_type == "business_rule":
        extras = {
            "sql_hint": sd.get("sql_hint") or rec.get("sql_hint"),
            "enforcement_mechanism": sd.get("enforcement_mechanism"),
            "affected_tables": sd.get("affected_tables") or [],
            "affected_columns": sd.get("affected_columns") or [],
            "business_impact": sd.get("business_impact"),
            "rule_id": sd.get("rule_id"),
        }
    elif rule_type == "constraint":
        extras = {
            "operator": sd.get("operator"),
            "values": sd.get("values") or [],
            "sql_fragment": sd.get("sql_fragment") or rec.get("sql_fragment"),
            "is_mandatory_filter": sd.get("is_mandatory_filter"),
        }
    elif rule_type == "derived_logic":
        extras = {
            "logic_id": sd.get("logic_id"),
            "sql_case_when": sd.get("sql_case_when") or rec.get("sql_case_when"),
            "affected_columns": sd.get("affected_columns") or [],
            "output_column": sd.get("output_column"),
            "business_rationale": sd.get("business_rationale"),
        }
    elif rule_type in {"role_semantics", "role_mapping"}:
        extras = {
            "match_type": sd.get("match_type"),
            "bound": sd.get("bound"),
            "column_id": sd.get("column_id"),
        }
    elif rule_type in {"kpi_target", "kpi"}:
        extras = {
            "table_context": None if str(sd.get("table_context") or "").lower() in _UNSET_TABLE_TOKENS else sd.get("table_context"),
            "dependencies": sd.get("dependencies") or [],
        }
    elif rule_type == "glossary":
        extras = {
            "term": sd.get("term") or norm.get("term") or rec.get("term"),
            "definition": sd.get("definition") or norm.get("definition"),
            "synonyms": norm.get("synonyms") or sd.get("synonyms") or [],
            "scope": sd.get("scope") or norm.get("scope"),
        }
    elif rule_type == "metric":
        extras = {
            "bound": sd.get("bound"),
            "conflict_flag": sd.get("conflict_flag"),
            "column_id": sd.get("column_id"),
        }
    return extras


def build_rule_proposed_fields(
    *,
    rule_type: str,
    rule_name: Optional[str],
    description: Optional[str],
    target_table: Optional[str],
    target_column: Optional[str],
    formula_sql: Optional[str],
    aggregation: Optional[str],
    null_handling: Optional[str],
    business_context: Optional[str],
    dependency_keys: Any,
    evidence: Any,
) -> Dict[str, Any]:
    """Merge persisted columns with evidence fallback and kind-specific extras."""
    mapped = extract_rule_column_fields(evidence, rule_type=rule_type, fallback_name=rule_name or "unnamed_rule")
    extras = kind_specific_proposed_fields(rule_type, evidence)

    shown_null_handling = null_handling or mapped.get("null_handling")
    if rule_type not in _NULL_HANDLING_TYPES:
        shown_null_handling = None

    proposed: Dict[str, Any] = {
        "rule_name": rule_name or mapped.get("rule_name"),
        "description": description or mapped.get("description"),
        "target_table": target_table or mapped.get("target_table"),
        "target_column": target_column or mapped.get("target_column"),
        "formula_sql": formula_sql or mapped.get("formula_sql"),
        "aggregation": aggregation or mapped.get("aggregation"),
        "null_handling": shown_null_handling,
        "business_context": business_context or mapped.get("business_context"),
        "dependency_keys": dependency_keys if dependency_keys else [],
    }
    proposed.update(extras)
    return proposed
