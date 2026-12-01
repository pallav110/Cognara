from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from pydantic import ValidationError

from knowledge_base.governance.metric_contract import (
    metric_question_text,
    validate_metric_contract,
)
from knowledge_base.governance.question_service import (
    _build_gate2_options,
    _build_gate2_question_text,
    _build_input_contract,
)
from knowledge_base.governance.record_field_contract import (
    missing_required_fields,
    orm_rule_to_dict,
)
from knowledge_base.hitl.schemas import MetricFormulaInput
from knowledge_base.hitl.schemas import ClarificationAnswer
from knowledge_base.governance.answer_service import _patch_metric_answer
from knowledge_base.governance.constants import GovernanceState
from knowledge_base.governance.schema_catalog import SchemaCatalog
from knowledge_base.governance.rule_validation import (
    RULE_TYPE_TO_GATE2_DOMAIN,
    classify_non_metric_rule,
    normalize_rule_validation,
    rule_is_review_ready,
)


@pytest.mark.parametrize("raw", [None, "", "{}", "[]", "not-json", '{"status":"unknown"}'])
def test_rule_validation_is_fail_closed(raw):
    rule = SimpleNamespace(validation_json=raw)
    assert normalize_rule_validation(raw)["status"] == "unvalidated"
    assert rule_is_review_ready(rule) is False


def test_rule_validation_accepts_only_explicit_pass_status():
    for status in ("valid", "valid_with_warning", "accepted", "approved"):
        assert rule_is_review_ready(SimpleNamespace(validation_json=f'{{"status":"{status}"}}'))


def test_flow_requires_two_document_backed_options_for_gate2():
    base = {
        "rule_type": "flow_state",
        "rule_name": "Ticket lifecycle",
        "validation_json": None,
        "source_claim_ids_json": '["clm_ticket"]',
    }
    one = SimpleNamespace(**base, evidence_json='{"structureddata":{"terminal_states":["RESOLVED"]}}')
    two = SimpleNamespace(**base, evidence_json='{"structureddata":{"terminal_states":["RESOLVED","CLOSED"]}}')

    assert classify_non_metric_rule(one)["status"] == "unvalidated"
    classified = classify_non_metric_rule(two)
    assert classified["status"] == "business_clarification_required"
    assert len(classified["options"]) == 2
    assert RULE_TYPE_TO_GATE2_DOMAIN["flow_state"] == "flow"


def _complete_metric(**overrides):
    values = {
        "rule_name": "Revenue",
        "formula_sql": "SUM(orders.amount)",
        "aggregation": "SUM",
        "synonyms_json": '["sales"]',
        "base_entity": "Order",
        "entity_grain": "One completed order",
        "valid_dimensions_json": '["Customer", "Product"]',
        "default_filters_json": '[{"status":"paid"}]',
        "exclusions_json": '[{"status":"cancelled"}]',
        "time_field": "Order date",
        "time_basis": "order event time",
        "currency": "USD",
        "unit": "currency",
        "null_handling": "skip_nulls",
        "duplicate_handling": "deduplicate by order identifier",
        "definition_owner": "Finance",
        "source_claim_ids_json": '["clm_revenue"]',
        "validation_cases_json": '[{"case":"paid order","expected":"included"}]',
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_complete_metric_contract_contains_every_pdf_field():
    result = validate_metric_contract(_complete_metric())
    assert result.complete is True
    assert result.status == "complete"


def test_metric_contract_reports_first_business_question_deterministically():
    result = validate_metric_contract(_complete_metric(base_entity=None, currency=None))
    assert result.missing_fields == ["base_entity", "currency"]
    assert result.finding_code == "metric_base_entity_unresolved"
    assert metric_question_text("Revenue", "base_entity") == "What business entity does “Revenue” measure?"


def test_empty_metric_policies_require_explicit_none_reason():
    empty = validate_metric_contract(_complete_metric(default_filters_json="[]", exclusions_json="[]"))
    assert "default_filters" in empty.missing_fields
    assert "exclusions" in empty.missing_fields

    explicit = validate_metric_contract(_complete_metric(
        default_filters_json='{"mode":"none","reason":"All governed records are included"}',
        exclusions_json='{"mode":"none","reason":"No business exclusions apply"}',
    ))
    assert explicit.complete is True


def test_gate2_metric_question_hides_schema_and_keeps_review_blocking():
    rule = _complete_metric(base_entity=None)
    validation = SimpleNamespace(errors=["orders.amount is unresolved"], warnings=[], bindings=[])
    code = "metric_base_entity_unresolved"
    text = _build_gate2_question_text(code, rule, validation)
    options = _build_gate2_options(code, rule, validation)
    contract = _build_input_contract(code, options)

    assert "orders.amount" not in text
    assert text == "What business entity does “Revenue” measure?"
    assert options[0].value == {"action": "needs_review"}
    assert contract.schema_name == "MetricFormulaInput"
    assert contract.allow_structured_value is True


@pytest.mark.parametrize(
    "finding_code",
    [
        "division_by_zero_warning",
        "conflicting_metric_definition",
        "missing_kpi_metric_binding",
        "invalid_rule_dependency",
    ],
)
def test_gate2_questions_never_expose_formula_or_schema_language(finding_code):
    rule = _complete_metric(rule_name="Unpaid balance")
    validation = SimpleNamespace(
        reason="orders.amount cannot join invoices.total_due",
        errors=["SELECT orders.amount FROM orders"],
        warnings=["NULLIF is required"],
        bindings=[],
    )

    text = _build_gate2_question_text(finding_code, rule, validation).lower()

    for forbidden in ("orders.amount", "invoices.total_due", "select ", " join ", "nullif"):
        assert forbidden not in text


def test_metric_answer_contract_rejects_unknown_fields_and_accepts_business_patch():
    with pytest.raises(ValidationError):
        MetricFormulaInput.model_validate({"invalid_key": "value"})

    patch = MetricFormulaInput.model_validate({
        "base_entity": "Order",
        "entity_grain": "One completed order",
    })
    assert patch.base_entity == "Order"
    assert patch.corrected_formula_sql is None


def test_publication_contract_quarantines_incomplete_metric():
    kind, record = orm_rule_to_dict(SimpleNamespace(
        rule_type="metric",
        rule_name="Revenue",
        description="Revenue proposal",
        formula_sql="SUM(orders.amount)",
        aggregation="SUM",
        null_handling="skip_nulls",
        target_table="orders",
        target_column="amount",
        business_context=None,
        record_key="rule:metric:revenue",
        approval_status="approved",
        version=1,
        synonyms_json=None,
        base_entity=None,
        entity_grain=None,
        valid_dimensions_json=None,
        default_filters_json=None,
        exclusions_json=None,
        time_field=None,
        time_basis=None,
        currency=None,
        unit=None,
        duplicate_handling=None,
        definition_owner=None,
        source_claim_ids_json=None,
        validation_cases_json=None,
    ))
    assert kind == "rule.metric"
    assert "base_entity" in missing_required_fields(kind, record)


@pytest.mark.asyncio
async def test_legacy_metric_patcher_cannot_auto_promote_incomplete_metric():
    rule = _complete_metric(
        record_key="rule:metric:revenue",
        target_table="orders",
        governance_state=GovernanceState.PENDING_CLARIFICATION.value,
        base_entity=None,
        source_claim_ids_json=None,
        validation_json=None,
        updated_at=None,
    )
    row = SimpleNamespace(question_id="q_metric", validation_error_json=None)
    answer = ClarificationAnswer(
        question_id="q_metric",
        action="provide",
        structured_value={"corrected_formula_sql": "SUM(orders.amount)"},
    )
    catalog = SchemaCatalog.from_snapshot({
        "tables": {"orders": {"columns": [{"name": "amount", "type": "DECIMAL"}]}}
    })

    with patch(
        "knowledge_base.governance.answer_service._load_rule_for_update",
        new=AsyncMock(return_value=rule),
    ), patch(
        "knowledge_base.governance.answer_service._create_user_answer_claim",
        new=AsyncMock(return_value="clm_answer"),
    ):
        await _patch_metric_answer(
            AsyncMock(),
            row=row,
            answer=answer,
            company_code="COMP",
            connection_id=1,
            run_id="run_1",
            catalog=catalog,
        )

    assert rule.governance_state == GovernanceState.PENDING_APPROVAL.value
    assert getattr(rule, "base_entity", None)  # autofilled — no Gate 2 quiz loop
    assert "metric_contract" in (rule.validation_json or "")


def test_autofill_metric_contract_fills_soft_gaps():
    from knowledge_base.governance.metric_contract import autofill_metric_contract_fields

    rule = SimpleNamespace(
        rule_name="Review Count",
        target_table="reviews",
        formula_sql="COUNT(reviews.review_id)",
        aggregation="COUNT",
        null_handling="skip_nulls",
        synonyms_json=None,
        base_entity=None,
        entity_grain=None,
        valid_dimensions_json=None,
        default_filters_json=None,
        exclusions_json=None,
        time_field=None,
        time_basis=None,
        currency=None,
        unit=None,
        duplicate_handling=None,
        definition_owner=None,
        source_claim_ids_json=None,
        validation_cases_json=None,
    )
    filled = autofill_metric_contract_fields(rule)
    assert "synonyms" in filled
    assert "base_entity" in filled
    assert validate_metric_contract(rule).complete is True
    assert rule.base_entity == "reviews"


def test_gate2_metric_finding_codes_drop_checklist():
    from knowledge_base.governance.metric_contract import gate2_metric_finding_codes

    assert gate2_metric_finding_codes(["metric_base_entity_unresolved", "unknown_identifier"]) == [
        "unknown_identifier"
    ]
    assert gate2_metric_finding_codes(["metric_synonyms_unresolved"]) == []
