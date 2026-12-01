"""Required / optional / not-applicable field contracts per KB record kind.

Used by run-log fill-rate HUD, required-field audits, and pre-promote quarantine.
Source, AI proposal, and approved text remain independent; AI is never required.
"""
from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple


def _is_filled(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, str) and not value.strip():
        return False
    if isinstance(value, (list, dict, tuple, set)) and not value:
        return False
    return True


# kind -> (required, optional, not_applicable)
_CONTRACTS: Dict[str, Dict[str, Tuple[str, ...]]] = {
    "entity.table": {
        "required": (
            "table_name", "technical_description", "business_description",
            "description_source", "description_confidence", "approval_status", "version",
        ),
        "optional": (
            "business_name", "source_description", "ai_proposed_description",
            "approved_description", "approved_by", "approved_at", "evidence_ids",
        ),
        "not_applicable": ("column_name", "data_type"),
        "identity": ("table_name",),
    },
    "entity.column": {
        "required": (
            "table_name", "column_name", "data_type", "technical_description",
            "business_description", "description_source", "description_confidence",
            "approval_status", "version",
        ),
        "optional": (
            "business_name", "source_description", "ai_proposed_description",
            "approved_description", "approved_by", "approved_at", "evidence_ids",
        ),
        "not_applicable": (),
        "identity": ("table_name", "column_name"),
    },
    "relationship": {
        "required": ("left_table", "left_column", "right_table", "right_column", "join_sql"),
        "optional": ("reason",),
        "not_applicable": (),
        "identity": ("left_table", "left_column", "right_table", "right_column"),
    },
    "rule.flow_state": {
        "required": ("rule_name", "description", "target_table"),
        "optional": ("stages", "status_column", "terminal_states", "primary_table", "business_context", "target_column"),
        "not_applicable": (
            "formula_sql", "aggregation", "null_handling",
            "sql_hint", "sql_fragment", "sql_case_when",
        ),
        "identity": ("rule_name",),
    },
    "rule.role_semantics": {
        "required": ("rule_name", "description", "target_table", "target_column"),
        "optional": ("business_context", "match_type"),
        "not_applicable": (
            "formula_sql", "aggregation", "null_handling",
            "sql_hint", "sql_fragment", "sql_case_when",
            "stages", "terminal_states", "primary_table", "status_column",
        ),
        "identity": ("rule_name",),
    },
    "rule.metric": {
        "required": (
            "rule_name", "description", "synonyms", "formula_sql", "aggregation",
            "base_entity", "entity_grain", "valid_dimensions", "default_filters",
            "exclusions", "time_field", "time_basis", "currency", "unit",
            "null_handling", "duplicate_handling", "definition_owner",
            "approval_status", "version", "evidence", "validation_cases",
        ),
        "optional": ("target_table", "target_column", "business_context"),
        "not_applicable": ("stages", "sql_fragment", "sql_case_when"),
        "identity": ("rule_name",),
    },
    "rule.constraint": {
        "required": ("rule_name", "description"),
        "optional": ("sql_fragment", "target_table", "target_column", "business_context"),
        "not_applicable": ("formula_sql", "aggregation", "null_handling", "stages"),
        "identity": ("rule_name",),
    },
    "rule.derived_logic": {
        "required": ("rule_name", "description"),
        "optional": ("sql_case_when", "target_table", "target_column", "business_context"),
        "not_applicable": ("aggregation", "null_handling", "stages"),
        "identity": ("rule_name",),
    },
    "rule.business_rule": {
        "required": ("rule_name", "description"),
        "optional": ("sql_hint", "target_table", "target_column", "business_context"),
        "not_applicable": ("aggregation", "null_handling", "stages"),
        "identity": ("rule_name",),
    },
    "rule.kpi": {
        "required": ("rule_name", "description"),
        "optional": ("formula_sql", "target_table", "business_context"),
        "not_applicable": ("stages", "sql_fragment"),
        "identity": ("rule_name",),
    },
}


def get_contract(kind: str) -> Optional[Dict[str, Tuple[str, ...]]]:
    return _CONTRACTS.get(kind)


def field_applicability(kind: str, field: str) -> str:
    """Return 'required' | 'optional' | 'not_applicable' | 'unspecified'."""
    contract = _CONTRACTS.get(kind)
    if not contract:
        return "unspecified"
    if field in contract["not_applicable"]:
        return "not_applicable"
    if field in contract["required"]:
        return "required"
    if field in contract["optional"]:
        return "optional"
    return "unspecified"


def missing_required_fields(kind: str, record: Dict[str, Any], *, identity_only: bool = False) -> List[str]:
    contract = _CONTRACTS.get(kind)
    if not contract:
        return []
    keys = contract["identity"] if identity_only else contract["required"]
    return [field for field in keys if not _is_filled(record.get(field))]


def audit_records(
    kind: str,
    records: Sequence[Dict[str, Any]],
    *,
    name_key: str = "record_key",
    identity_only: bool = False,
) -> Dict[str, Any]:
    """Walk every record and return pass/fail counts plus required-field violators."""
    violators: List[Dict[str, Any]] = []
    for i, rec in enumerate(records):
        missing = missing_required_fields(kind, rec, identity_only=identity_only)
        if missing:
            name = rec.get(name_key) or rec.get("record_key") or rec.get("table_name") or rec.get("rule_name") or f"#{i + 1}"
            violators.append({"name": name, "missing": missing, "index": i})
    return {
        "kind": kind,
        "total": len(records),
        "passed": len(records) - len(violators),
        "failed": len(violators),
        "violators": violators,
    }


def orm_entity_to_dict(ent: Any) -> Tuple[str, Dict[str, Any]]:
    entity_type = str(getattr(ent, "entity_type", "") or "table")
    kind = f"entity.{entity_type}" if entity_type in ("table", "column") else "entity.table"
    return kind, {
        "table_name": getattr(ent, "table_name", None),
        "column_name": getattr(ent, "column_name", None),
        "business_name": getattr(ent, "business_name", None),
        "technical_description": getattr(ent, "technical_description", None),
        "source_description": getattr(ent, "source_description", None),
        "ai_proposed_description": getattr(ent, "ai_proposed_description", None),
        "business_description": getattr(ent, "business_description", None),
        "approved_description": getattr(ent, "approved_description", None),
        "description_source": getattr(ent, "description_source", None),
        "description_confidence": getattr(ent, "description_confidence", None),
        "approval_status": getattr(ent, "approval_status", None),
        "approved_by": getattr(ent, "approved_by", None),
        "approved_at": getattr(ent, "approved_at", None),
        "version": getattr(ent, "version", None),
        "evidence_ids": getattr(ent, "evidence_ids_json", None),
        "data_type": getattr(ent, "data_type", None),
        "record_key": getattr(ent, "record_key", None),
    }


def orm_relationship_to_dict(rel: Any) -> Tuple[str, Dict[str, Any]]:
    return "relationship", {
        "left_table": getattr(rel, "left_table", None),
        "left_column": getattr(rel, "left_column", None),
        "right_table": getattr(rel, "right_table", None),
        "right_column": getattr(rel, "right_column", None),
        "join_sql": getattr(rel, "join_sql", None),
        "reason": getattr(rel, "reason", None),
        "record_key": getattr(rel, "record_key", None),
    }


def orm_rule_to_dict(rule: Any) -> Tuple[str, Dict[str, Any]]:
    rule_type = str(getattr(rule, "rule_type", "") or "unknown")
    kind = f"rule.{rule_type}"
    return kind, {
        "rule_name": getattr(rule, "rule_name", None),
        "description": getattr(rule, "description", None),
        "target_table": getattr(rule, "target_table", None),
        "target_column": getattr(rule, "target_column", None),
        "formula_sql": getattr(rule, "formula_sql", None),
        "aggregation": getattr(rule, "aggregation", None),
        "null_handling": getattr(rule, "null_handling", None),
        "synonyms": getattr(rule, "synonyms_json", None),
        "base_entity": getattr(rule, "base_entity", None),
        "entity_grain": getattr(rule, "entity_grain", None),
        "valid_dimensions": getattr(rule, "valid_dimensions_json", None),
        "default_filters": getattr(rule, "default_filters_json", None),
        "exclusions": getattr(rule, "exclusions_json", None),
        "time_field": getattr(rule, "time_field", None),
        "time_basis": getattr(rule, "time_basis", None),
        "currency": getattr(rule, "currency", None),
        "unit": getattr(rule, "unit", None),
        "duplicate_handling": getattr(rule, "duplicate_handling", None),
        "definition_owner": getattr(rule, "definition_owner", None),
        "approval_status": getattr(rule, "approval_status", None),
        "version": getattr(rule, "version", None),
        "evidence": getattr(rule, "source_claim_ids_json", None),
        "validation_cases": getattr(rule, "validation_cases_json", None),
        "business_context": getattr(rule, "business_context", None),
        "record_key": getattr(rule, "record_key", None),
    }


def audit_orm_rows(entities: Iterable[Any], relationships: Iterable[Any], rules: Iterable[Any]) -> Dict[str, Any]:
    """Contract audit across staged ORM rows, grouped by kind."""
    grouped: Dict[str, List[Dict[str, Any]]] = {}
    for ent in entities:
        kind, rec = orm_entity_to_dict(ent)
        grouped.setdefault(kind, []).append(rec)
    for rel in relationships:
        kind, rec = orm_relationship_to_dict(rel)
        grouped.setdefault(kind, []).append(rec)
    for rule in rules:
        kind, rec = orm_rule_to_dict(rule)
        grouped.setdefault(kind, []).append(rec)

    by_kind = {kind: audit_records(kind, recs) for kind, recs in grouped.items()}
    total_failed = sum(item["failed"] for item in by_kind.values())
    total = sum(item["total"] for item in by_kind.values())
    identity_failed = 0
    identity_violators: List[Dict[str, Any]] = []
    for kind, recs in grouped.items():
        ident = audit_records(kind, recs, identity_only=True)
        identity_failed += ident["failed"]
        for v in ident["violators"]:
            identity_violators.append({"kind": kind, **v})
    return {
        "total": total,
        "failed": total_failed,
        "passed": total - total_failed,
        "identity_failed": identity_failed,
        "identity_violators": identity_violators,
        "by_kind": by_kind,
    }
