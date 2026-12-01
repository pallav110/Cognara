"""Deterministic Stage 5 completeness checks for governed metrics."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, MutableMapping, Optional, Sequence

from knowledge_base.governance.utils import safe_json_dumps, safe_json_loads


METRIC_REQUIRED_FIELDS = (
    "rule_name",
    "synonyms",
    "formula_sql",
    "aggregation",
    "base_entity",
    "entity_grain",
    "valid_dimensions",
    "default_filters",
    "exclusions",
    "time_field",
    "time_basis",
    "currency",
    "unit",
    "null_handling",
    "duplicate_handling",
    "definition_owner",
    "evidence_ids",
    "validation_cases",
)

# Soft contract gaps are autofilled or parked — Gate 2 only asks real ambiguity.
_JSON_FIELDS = {
    "synonyms": "synonyms_json",
    "valid_dimensions": "valid_dimensions_json",
    "default_filters": "default_filters_json",
    "exclusions": "exclusions_json",
    "validation_cases": "validation_cases_json",
    "evidence_ids": "source_claim_ids_json",
}

_NONE_POLICY = {"mode": "none", "reason": "system_default_no_policy"}


@dataclass(frozen=True)
class MetricContractResult:
    status: str
    missing_fields: List[str]

    @property
    def complete(self) -> bool:
        return not self.missing_fields

    @property
    def finding_code(self) -> str | None:
        if not self.missing_fields:
            return None
        return f"metric_{self.missing_fields[0]}_unresolved"


def _raw(record: Any, key: str) -> Any:
    if isinstance(record, Mapping):
        value = record.get(key)
        nested = record.get("structureddata")
        if value is None and isinstance(nested, Mapping):
            value = nested.get(key)
        return value
    return getattr(record, key, None)


def _is_missing(value: Any, field: str) -> bool:
    if value is None or (isinstance(value, str) and not value.strip()):
        return True
    if isinstance(value, (list, dict)) and not value:
        return True
    if field in {"default_filters", "exclusions"} and isinstance(value, dict):
        if value.get("mode") != "none" or not str(value.get("reason") or "").strip():
            return True
    return False


def _set_field(record: Any, field: str, value: Any) -> None:
    storage = _JSON_FIELDS.get(field, field)
    if field == "evidence_ids":
        payload = safe_json_dumps(value) if not isinstance(value, str) else value
        if isinstance(record, MutableMapping):
            record["evidence_ids"] = value
            record["source_claim_ids"] = value
            nested = record.get("structureddata")
            if isinstance(nested, dict):
                nested["evidence_ids"] = value
        else:
            setattr(record, "source_claim_ids_json", payload)
        return
    if storage.endswith("_json"):
        payload = safe_json_dumps(value) if not isinstance(value, str) else value
        if isinstance(record, MutableMapping):
            record[field] = value
            nested = record.get("structureddata")
            if isinstance(nested, dict):
                nested[field] = value
        else:
            setattr(record, storage, payload)
        return
    if isinstance(record, MutableMapping):
        record[field] = value
        nested = record.get("structureddata")
        if isinstance(nested, dict):
            nested[field] = value
    else:
        setattr(record, storage, value)


def metric_definition_values(record: Any) -> Dict[str, Any]:
    """Return one normalized view for staged ORM rows and agent proposals."""
    values: Dict[str, Any] = {}
    for field in METRIC_REQUIRED_FIELDS:
        storage_key = _JSON_FIELDS.get(field, field)
        value = _raw(record, storage_key)
        if value is None and storage_key != field:
            value = _raw(record, field)
        if isinstance(value, str) and storage_key.endswith("_json"):
            value = safe_json_loads(value, default=None)
        values[field] = value

    values["formula_sql"] = values["formula_sql"] or _raw(record, "formula")
    values["rule_name"] = values["rule_name"] or _raw(record, "metric_name")
    evidence_ids = values["evidence_ids"]
    if evidence_ids is None:
        evidence_ids = _raw(record, "source_claim_ids")
    values["evidence_ids"] = evidence_ids
    return values


def validate_metric_contract(record: Any) -> MetricContractResult:
    values = metric_definition_values(record)
    missing: List[str] = []
    for field in METRIC_REQUIRED_FIELDS:
        if _is_missing(values.get(field), field):
            missing.append(field)
    return MetricContractResult(
        status="complete" if not missing else "business_clarification_required",
        missing_fields=missing,
    )


def autofill_metric_contract_fields(record: Any) -> List[str]:
    """
    Fill empty soft metadata from table/name defaults so Gate 2 is not a form quiz.

    Never invents formula_sql / rule_name. Returns names of fields filled.
    """
    values = metric_definition_values(record)
    table = str(_raw(record, "target_table") or _raw(record, "table") or "").strip()
    name = str(values.get("rule_name") or _raw(record, "metric_name") or "metric").strip()
    friendly = name.replace("_", " ").strip() or "metric"
    entity = table.replace("_", " ").strip() or "record"

    defaults: Dict[str, Any] = {
        "synonyms": [friendly],
        "aggregation": "CUSTOM",
        "base_entity": entity,
        "entity_grain": f"one {table} row" if table else "one row",
        "valid_dimensions": ["time"],
        "default_filters": dict(_NONE_POLICY),
        "exclusions": dict(_NONE_POLICY),
        "time_field": "unspecified",
        "time_basis": "event time",
        "currency": "unspecified",
        "unit": "quantity",
        "null_handling": "skip_nulls",
        "duplicate_handling": "count each row once",
        "definition_owner": "system_default",
        "evidence_ids": ["system_autofill"],
        "validation_cases": [{"case": "system_autofill", "expected": friendly}],
    }

    filled: List[str] = []
    for field, default in defaults.items():
        if field not in METRIC_REQUIRED_FIELDS:
            continue
        if not _is_missing(values.get(field), field):
            continue
        _set_field(record, field, default)
        filled.append(field)
    return filled


def gate2_metric_finding_codes(finding_codes: Optional[Sequence[str]]) -> List[str]:
    """Keep only real ambiguity findings — drop checklist metric_*_unresolved codes."""
    out: List[str] = []
    for code in finding_codes or []:
        if not code:
            continue
        c = str(code)
        if c.startswith("metric_") and c.endswith("_unresolved"):
            continue
        out.append(c)
    return out


def metric_question_text(metric_name: str, missing_field: str) -> str:
    """Ask a business decision without exposing physical schema names."""
    label = (metric_name or "this metric").strip()
    prompts = {
        "synonyms": f"Which business terms should mean the same thing as “{label}”?",
        "base_entity": f"What business entity does “{label}” measure?",
        "entity_grain": f"What should one record counted by “{label}” represent?",
        "valid_dimensions": f"Which business dimensions may “{label}” be broken down by?",
        "default_filters": f"Which records should “{label}” include by default?",
        "exclusions": f"Which records must “{label}” exclude?",
        "time_field": f"Which business event date should “{label}” use?",
        "time_basis": f"What time basis should “{label}” use?",
        "currency": f"Which currency applies to “{label}”?",
        "unit": f"What unit should “{label}” be reported in?",
        "null_handling": f"How should missing values affect “{label}”?",
        "duplicate_handling": f"How should duplicate business records affect “{label}”?",
        "definition_owner": f"Who owns the business definition of “{label}”?",
        "evidence_ids": f"Which approved evidence supports the definition of “{label}”?",
        "validation_cases": f"Which expected examples should validate “{label}”?",
        "formula_sql": f"How should “{label}” be calculated?",
        "aggregation": f"How should “{label}” aggregate across records?",
    }
    return prompts.get(missing_field, f"What is the approved business definition of “{label}”?")
