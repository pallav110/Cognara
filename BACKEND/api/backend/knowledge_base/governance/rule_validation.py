"""Shared Stage 5-7 validation contract for governed knowledge rules."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List

from knowledge_base.governance.constants import ApprovalStatus, GovernanceState
from knowledge_base.governance.utils import safe_json_loads


RULE_TYPE_TO_GATE2_DOMAIN = {
    "flow_state": "flow",
    "kpi_target": "kpi",
    "role_semantics": "role_mapping",
    "business_rule": "business_rule",
    "glossary": "glossary",
}

ACCEPTED_RULE_VALIDATION_STATUS = "accepted"
ACCEPTED_RULE_VALIDATION_STATUSES = frozenset({
    "valid", "valid_with_warning", "accepted", "approved",
})
CLARIFICATION_RULE_VALIDATION_STATUS = "business_clarification_required"
UNVALIDATED_RULE_VALIDATION_STATUS = "unvalidated"
EXCLUDED_RULE_VALIDATION_STATUSES = frozenset({"invalid", "rejected", "error"})


@dataclass(frozen=True)
class SemanticRuleContract:
    """Approval contract for organization-owned KPI and policy proposals."""

    complete: bool
    missing_fields: List[str] = field(default_factory=list)


def _rule_evidence(rule: Any) -> Dict[str, Any]:
    evidence = safe_json_loads(getattr(rule, "evidence_json", None), default={}) or {}
    if not isinstance(evidence, dict):
        return {}
    structured = evidence.get("structureddata")
    return structured if isinstance(structured, dict) else evidence


def validate_semantic_rule_contract(rule: Any) -> SemanticRuleContract:
    """Require binding and evidence before a KPI or policy governs answers."""
    rule_type = str(getattr(rule, "rule_type", "") or "")
    if rule_type not in {"kpi", "kpi_target", "business_rule"}:
        return SemanticRuleContract(complete=True)

    evidence = _rule_evidence(rule)
    source_claims = safe_json_loads(getattr(rule, "source_claim_ids_json", None), default=[]) or []
    if not source_claims:
        source_claims = evidence.get("source_claim_ids") or []
    if not isinstance(source_claims, list):
        source_claims = [source_claims] if source_claims else []

    missing: List[str] = []
    if not str(getattr(rule, "description", "") or "").strip():
        missing.append("description")
    if not source_claims:
        missing.append("evidence")

    if rule_type in {"kpi", "kpi_target"}:
        formula = str(getattr(rule, "formula_sql", "") or evidence.get("formula") or "").strip()
        dependencies = safe_json_loads(getattr(rule, "dependency_keys_json", None), default=[]) or evidence.get("dependencies") or []
        scope = str(getattr(rule, "target_table", "") or evidence.get("table_context") or "").strip()
        if not formula:
            missing.append("formula_sql")
        if not dependencies:
            missing.append("dependencies")
        if not scope or scope.lower() in {"unknown", "unspecified", "none"}:
            missing.append("target_table")
        if not str(evidence.get("entity_grain") or "").strip():
            missing.append("entity_grain")
        if not bool(evidence.get("filters_defined")):
            missing.append("default_filters")
        if not bool(evidence.get("exclusions_defined")):
            missing.append("exclusions")
        if not str(evidence.get("time_basis") or "").strip():
            missing.append("time_basis")
        if not str(evidence.get("duplicate_handling") or "").strip():
            missing.append("duplicate_handling")
        if evidence.get("unresolved_dependencies") or evidence.get("unresolved_columns"):
            missing.append("resolved_bindings")
    else:
        enforcement = str(evidence.get("enforcement_mechanism") or "").strip()
        scope = list(evidence.get("affected_tables") or []) or list(evidence.get("affected_columns") or [])
        if getattr(rule, "target_table", None):
            scope.append(getattr(rule, "target_table"))
        if not enforcement:
            missing.append("enforcement_mechanism")
        if not scope:
            missing.append("affected_scope")
        if evidence.get("unknown_tables") or evidence.get("unknown_columns"):
            missing.append("resolved_bindings")

    return SemanticRuleContract(complete=not missing, missing_fields=missing)


def normalize_rule_validation(value: Any) -> Dict[str, Any]:
    """Return a rule validation object with a fail-closed normalized status."""
    payload = safe_json_loads(value, default={}) if not isinstance(value, dict) else value
    payload = dict(payload) if isinstance(payload, dict) else {}
    status = str(payload.get("status") or UNVALIDATED_RULE_VALIDATION_STATUS).strip().lower()
    known = (
        ACCEPTED_RULE_VALIDATION_STATUSES
        | EXCLUDED_RULE_VALIDATION_STATUSES
        | {CLARIFICATION_RULE_VALIDATION_STATUS, UNVALIDATED_RULE_VALIDATION_STATUS}
    )
    payload["status"] = status if status in known else UNVALIDATED_RULE_VALIDATION_STATUS
    return payload


def rule_is_review_ready(rule: Any) -> bool:
    # KPI and policy proposals have a different validation shape from executable
    # metric expressions.  They are allowed to reach Final Review as proposals,
    # but can only be published once their explicit business contract is complete
    # and no prior validator has recorded a hard error.
    if str(getattr(rule, "rule_type", "") or "") in {
        "kpi", "kpi_target", "business_rule",
    }:
        validation = normalize_rule_validation(getattr(rule, "validation_json", None))
        if validation["status"] in EXCLUDED_RULE_VALIDATION_STATUSES:
            return False
        return validate_semantic_rule_contract(rule).complete
    return normalize_rule_validation(getattr(rule, "validation_json", None))["status"] in (
        ACCEPTED_RULE_VALIDATION_STATUSES
    )


def _flow_options(rule: Any) -> List[Dict[str, Any]]:
    evidence = safe_json_loads(getattr(rule, "evidence_json", None), default={}) or {}
    structured = evidence.get("structureddata") if isinstance(evidence, dict) else {}
    structured = structured if isinstance(structured, dict) else {}
    states = structured.get("terminal_states") or []
    if not isinstance(states, list):
        return []
    process_name = str(
        structured.get("flow_name") or getattr(rule, "rule_name", None) or "Business process"
    ).strip()
    unique = list(dict.fromkeys(str(state).strip() for state in states if str(state).strip()))
    return [
        {
            "option_id": f"flow_state_{index}",
            "label": f"Treat {state.replace('_', ' ').lower()} as the completed state",
            "value": {"process_name": process_name, "state": state},
            "evidence": {"source": "documented_flow_state"},
        }
        for index, state in enumerate(unique, start=1)
    ]


def classify_non_metric_rule(rule: Any) -> Dict[str, Any]:
    """Classify a proposal; only evidence-backed, answerable ambiguity reaches Gate 2."""
    current = normalize_rule_validation(getattr(rule, "validation_json", None))
    if current["status"] != UNVALIDATED_RULE_VALIDATION_STATUS:
        return current

    options = _flow_options(rule) if getattr(rule, "rule_type", None) == "flow_state" else []
    claim_ids = safe_json_loads(getattr(rule, "source_claim_ids_json", None), default=[]) or []
    if len(options) >= 2 and claim_ids:
        return {
            "status": CLARIFICATION_RULE_VALIDATION_STATUS,
            "finding_code": CLARIFICATION_RULE_VALIDATION_STATUS,
            "options": options,
        }
    return {"status": UNVALIDATED_RULE_VALIDATION_STATUS}


def classify_staged_non_metric_rules(rules: Iterable[Any]) -> Dict[str, int]:
    """Persist classification onto staged ORM rows and return audit counts.

    An LLM-generated organization rule is a proposal, not an invalid record just
    because it lacks a deterministic expression validator.  Keep KPIs, business
    rules, flow_state, role_semantics, and glossary terms visible for compact
    Final Review; the semantic/validation contract and publication service still
    prevent an incomplete proposal from becoming answer authority.
    """
    from knowledge_base.governance.utils import safe_json_dumps

    counts = {
        "accepted": 0,
        "clarification_required": 0,
        "proposal_pending_review": 0,
        "unvalidated": 0,
        "excluded": 0,
    }
    for rule in rules:
        if getattr(rule, "rule_type", None) == "metric":
            continue
        validation = classify_non_metric_rule(rule)
        status = validation["status"]
        rule.validation_json = safe_json_dumps(validation)
        if status in ACCEPTED_RULE_VALIDATION_STATUSES:
            rule.governance_state = GovernanceState.PENDING_APPROVAL.value
            counts["accepted"] += 1
        elif status == CLARIFICATION_RULE_VALIDATION_STATUS:
            rule.governance_state = GovernanceState.PENDING_CLARIFICATION.value
            counts["clarification_required"] += 1
        elif status == UNVALIDATED_RULE_VALIDATION_STATUS:
            if getattr(rule, "rule_type", None) in {
                "kpi", "kpi_target", "business_rule", "flow_state",
                "role_semantics", "glossary",
            }:
                rule.governance_state = GovernanceState.PENDING_APPROVAL.value
                rule.approval_status = ApprovalStatus.PENDING_REVIEW.value
                counts["proposal_pending_review"] += 1
            else:
                rule.governance_state = GovernanceState.REJECTED.value
                rule.approval_status = ApprovalStatus.REJECTED.value
                counts["unvalidated"] += 1
        else:
            rule.governance_state = GovernanceState.REJECTED.value
            rule.approval_status = ApprovalStatus.REJECTED.value
            counts["excluded"] += 1
    return counts


def gate2_conflicts_for_rules(rules: Iterable[Any]) -> List[Dict[str, Any]]:
    groups: List[Dict[str, Any]] = []
    for rule in rules:
        validation = normalize_rule_validation(getattr(rule, "validation_json", None))
        if validation["status"] != CLARIFICATION_RULE_VALIDATION_STATUS:
            continue
        options = validation.get("options") or []
        if len(options) < 2:
            continue
        domain = RULE_TYPE_TO_GATE2_DOMAIN.get(getattr(rule, "rule_type", ""))
        if not domain:
            continue
        groups.append({
            "finding_code": CLARIFICATION_RULE_VALIDATION_STATUS,
            "subject_key": rule.record_key,
            "domain": domain,
            "linked_id": rule.id,
            "question_text": f"What should ‘{str(rule.rule_name).replace('_', ' ')}’ mean?",
            "options": options,
        })
    return groups
