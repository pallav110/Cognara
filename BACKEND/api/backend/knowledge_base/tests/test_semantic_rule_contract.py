import json

from models import KBKnowledgeRule
from knowledge_base.governance.constants import ApprovalStatus, GovernanceState
from knowledge_base.governance.rule_validation import (
    classify_staged_non_metric_rules,
    rule_is_review_ready,
    validate_semantic_rule_contract,
)


def _rule(**overrides):
    values = {
        "rule_type": "kpi_target",
        "rule_name": "monthly_revenue_target",
        "description": "Monthly revenue target.",
        "target_table": "orders",
        "formula_sql": "SUM(orders.amount)",
        "source_claim_ids_json": json.dumps(["clm_kpi_1"]),
        "evidence_json": json.dumps({"structureddata": {
            "dependencies": ["total_revenue"],
            "entity_grain": "one order",
            "filters_defined": True,
            "exclusions_defined": True,
            "time_basis": "not_time_based",
            "duplicate_handling": "one row per order",
        }}),
    }
    values.update(overrides)
    return KBKnowledgeRule(**values)


def test_kpi_contract_requires_formula_scope_dependencies_and_evidence():
    assert validate_semantic_rule_contract(_rule()).complete is True

    result = validate_semantic_rule_contract(_rule(
        formula_sql=None,
        target_table=None,
        source_claim_ids_json=None,
        evidence_json=json.dumps({"structureddata": {"dependencies": []}}),
    ))
    assert result.complete is False
    assert set(result.missing_fields) == {
        "formula_sql", "dependencies", "target_table", "evidence",
        "entity_grain", "default_filters", "exclusions", "time_basis",
        "duplicate_handling",
    }


def test_business_rule_contract_requires_evidence_scope_and_enforcement():
    rule = _rule(
        rule_type="business_rule",
        formula_sql=None,
        source_claim_ids_json=json.dumps(["clm_rule_1"]),
        evidence_json=json.dumps({"structureddata": {
            "enforcement_mechanism": "exclude cancelled orders from reporting",
            "affected_tables": ["orders"],
        }}),
    )
    assert validate_semantic_rule_contract(rule).complete is True

    incomplete = validate_semantic_rule_contract(_rule(
        rule_type="business_rule",
        formula_sql=None,
        target_table=None,
        source_claim_ids_json=None,
        evidence_json=json.dumps({"structureddata": {}}),
    ))
    assert set(incomplete.missing_fields) == {"evidence", "enforcement_mechanism", "affected_scope"}


def test_semantic_proposals_stay_reviewable_not_rejected_before_final_review():
    kpi = _rule(
        validation_json=None,
        approval_status=ApprovalStatus.PENDING_REVIEW.value,
        governance_state=GovernanceState.PENDING_APPROVAL.value,
    )
    business_rule = _rule(
        rule_type="business_rule",
        formula_sql=None,
        evidence_json=json.dumps({"structureddata": {
            "enforcement_mechanism": "Exclude cancelled orders",
            "affected_tables": ["orders"],
        }}),
        validation_json=None,
        approval_status=ApprovalStatus.PENDING_REVIEW.value,
        governance_state=GovernanceState.PENDING_APPROVAL.value,
    )

    result = classify_staged_non_metric_rules([kpi, business_rule])

    assert result["proposal_pending_review"] == 2
    assert kpi.governance_state == GovernanceState.PENDING_APPROVAL.value
    assert business_rule.governance_state == GovernanceState.PENDING_APPROVAL.value
    assert kpi.approval_status == ApprovalStatus.PENDING_REVIEW.value
    assert business_rule.approval_status == ApprovalStatus.PENDING_REVIEW.value
    assert rule_is_review_ready(kpi) is True
    assert rule_is_review_ready(business_rule) is True


def test_incomplete_semantic_rule_is_not_publish_ready():
    incomplete = _rule(source_claim_ids_json=None)
    assert validate_semantic_rule_contract(incomplete).complete is False
    assert rule_is_review_ready(incomplete) is False
