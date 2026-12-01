"""
Unit tests for Gate 2 Answer Hardening, Route Standardization, and Domain Patchers.
Target: Task 1.1 - 1.2 in KB Pipeline Segment B2 Task Plan.
"""

import json
import pytest
from unittest.mock import AsyncMock, patch

from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from models import Base, KBHitlQueue, KBKnowledgeClaim, KBKnowledgeRelationship, KBKnowledgeRule, KBPipelineRun
from knowledge_base.governance.answer_service import (
    BatchValidationError,
    submit_gate2_answers,
)

_claim_counter = 1000

@event.listens_for(KBKnowledgeClaim, "before_insert")
def _auto_id_claim(mapper, connection, target):
    global _claim_counter
    if target.id is None:
        _claim_counter += 1
        target.id = _claim_counter

from knowledge_base.governance.constants import (
    ApprovalStatus,
    Gate,
    GovernanceState,
    WorkflowState,
)
from knowledge_base.hitl.schemas import (
    BusinessRuleInput,
    ClarificationAnswer,
    ClarificationAnswerBatch,
    DerivedLogicInput,
    FlowStateInput,
    GlossaryDefinitionInput,
    KpiBindingInput,
    MandatoryFilterInput,
    MetricFormulaInput,
    RelationshipSemanticInput,
    RoleMappingInput,
)


class MockAsyncSession:
    def __init__(self, sync_session):
        self.sync = sync_session

    async def execute(self, statement, *args, **kwargs):
        return self.sync.execute(statement, *args, **kwargs)

    async def flush(self):
        self.sync.flush()

    async def commit(self):
        self.sync.commit()

    async def rollback(self):
        self.sync.rollback()

    async def refresh(self, instance):
        self.sync.refresh(instance)

    def add(self, instance):
        self.sync.add(instance)

    def add_all(self, instances):
        self.sync.add_all(instances)


@pytest.fixture
def db_session():
    engine = create_engine("sqlite:///:memory:", echo=False)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    session = Session()
    mock_async = MockAsyncSession(session)
    yield mock_async
    session.close()


def _create_test_run(*, id: int, company_code: str, connection_id: int, run_id: str, workflow_state: str, current_gate: str = None, current_round: int = 1, schema_snapshot_json: str = "{}") -> KBPipelineRun:
    return KBPipelineRun(
        id=id,
        run_id=run_id,
        company_code=company_code,
        connection_id=connection_id,
        workflow_state=workflow_state,
        current_gate=current_gate,
        current_round=current_round,
        schema_fingerprint="fp_test123",
        schema_snapshot_json=schema_snapshot_json,
        document_manifest_json="{}",
    )


@pytest.mark.asyncio
async def test_gate2_answer_missing_or_duplicate_question_id_rejects(db_session):
    company_code = "COMP_TEST"
    connection_id = 1
    run_id = "run_gate2_test_1"

    run = _create_test_run(
        id=1,
        company_code=company_code,
        connection_id=connection_id,
        run_id=run_id,
        workflow_state=WorkflowState.SEMANTIC_CLARIFICATION.value,
        current_gate=Gate.SEMANTIC_CLARIFICATION.value,
        current_round=1,
        schema_snapshot_json=json.dumps({"tables": {"orders": {"columns": {"id": {"type": "INTEGER"}}}}}),
    )
    db_session.add(run)

    rule1 = KBKnowledgeRule(
        id=101,
        company_code=company_code,
        connection_id=connection_id,
        run_id=run_id,
        record_key="rule:metric:rev:orders",
        rule_type="metric",
        rule_name="revenue",
        target_table="orders",
        governance_state=GovernanceState.PENDING_CLARIFICATION.value,
    )
    rule2 = KBKnowledgeRule(
        id=102,
        company_code=company_code,
        connection_id=connection_id,
        run_id=run_id,
        record_key="rule:metric:qty:orders",
        rule_type="metric",
        rule_name="quantity",
        target_table="orders",
        governance_state=GovernanceState.PENDING_CLARIFICATION.value,
    )
    db_session.add_all([rule1, rule2])
    await db_session.flush()

    q1 = KBHitlQueue(
        id=201,
        company_code=company_code,
        connection_id=connection_id,
        run_id=run_id,
        gate=Gate.SEMANTIC_CLARIFICATION.value,
        round=1,
        question_id="q_1",
        domain="metric",
        linked_kind="rule",
        linked_id=rule1.id,
        status="pending",
        payload_json=json.dumps({"question_id": "q_1"}),
    )
    q2 = KBHitlQueue(
        id=202,
        company_code=company_code,
        connection_id=connection_id,
        run_id=run_id,
        gate=Gate.SEMANTIC_CLARIFICATION.value,
        round=1,
        question_id="q_2",
        domain="metric",
        linked_kind="rule",
        linked_id=rule2.id,
        status="pending",
        payload_json=json.dumps({"question_id": "q_2"}),
    )
    db_session.add_all([q1, q2])
    await db_session.commit()

    # Case 1: Missing question_id (submitting only q_1)
    incomplete_batch = ClarificationAnswerBatch(
        answers=[
            ClarificationAnswer(
                question_id="q_1",
                action="provide",
                structured_value={"corrected_formula_sql": "SUM(orders.amount)"},
            )
        ]
    )
    with pytest.raises(BatchValidationError, match="Answer batch mismatch"):
        await submit_gate2_answers(
            db_session,
            company_code=company_code,
            connection_id=connection_id,
            run_id=run_id,
            submission=incomplete_batch,
        )

    # Case 2: Duplicate question_id
    duplicate_batch = ClarificationAnswerBatch(
        answers=[
            ClarificationAnswer(
                question_id="q_1",
                action="provide",
                structured_value={"corrected_formula_sql": "SUM(orders.amount)"},
            ),
            ClarificationAnswer(
                question_id="q_1",
                action="provide",
                structured_value={"corrected_formula_sql": "COUNT(*)"},
            ),
        ]
    )
    with pytest.raises(BatchValidationError, match="contains duplicate question IDs"):
        await submit_gate2_answers(
            db_session,
            company_code=company_code,
            connection_id=connection_id,
            run_id=run_id,
            submission=duplicate_batch,
        )


@pytest.mark.asyncio
async def test_gate2_answer_two_pass_validation_rollback(db_session):
    company_code = "COMP_TEST"
    connection_id = 1
    run_id = "run_two_pass_test"

    run = _create_test_run(
        id=2,
        company_code=company_code,
        connection_id=connection_id,
        run_id=run_id,
        workflow_state=WorkflowState.SEMANTIC_CLARIFICATION.value,
        current_gate=Gate.SEMANTIC_CLARIFICATION.value,
        current_round=1,
        schema_snapshot_json=json.dumps({
            "tables": {
                "orders": {"columns": {"amount": {"type": "DECIMAL"}}}
            }
        }),
    )
    db_session.add(run)

    rule1 = KBKnowledgeRule(
        id=103,
        company_code=company_code,
        connection_id=connection_id,
        run_id=run_id,
        record_key="rule:metric:valid:orders",
        rule_type="metric",
        rule_name="valid_metric",
        target_table="orders",
        governance_state=GovernanceState.PENDING_CLARIFICATION.value,
    )
    rule2 = KBKnowledgeRule(
        id=104,
        company_code=company_code,
        connection_id=connection_id,
        run_id=run_id,
        record_key="rule:metric:invalid:orders",
        rule_type="metric",
        rule_name="invalid_metric",
        target_table="orders",
        governance_state=GovernanceState.PENDING_CLARIFICATION.value,
    )
    db_session.add_all([rule1, rule2])
    await db_session.flush()

    q1 = KBHitlQueue(
        id=203,
        company_code=company_code,
        connection_id=connection_id,
        run_id=run_id,
        gate=Gate.SEMANTIC_CLARIFICATION.value,
        round=1,
        question_id="q_v1",
        domain="metric",
        linked_kind="rule",
        linked_id=rule1.id,
        status="pending",
        payload_json=json.dumps({"question_id": "q_v1"}),
    )
    q2 = KBHitlQueue(
        id=204,
        company_code=company_code,
        connection_id=connection_id,
        run_id=run_id,
        gate=Gate.SEMANTIC_CLARIFICATION.value,
        round=1,
        question_id="q_v2",
        domain="metric",
        linked_kind="rule",
        linked_id=rule2.id,
        status="pending",
        payload_json=json.dumps({"question_id": "q_v2"}),
    )
    db_session.add_all([q1, q2])
    await db_session.commit()

    # q_v1 is valid, q_v2 passes invalid payload structure
    batch = ClarificationAnswerBatch(
        answers=[
            ClarificationAnswer(
                question_id="q_v1",
                action="provide",
                structured_value={"corrected_formula_sql": "SUM(orders.amount)"},
            ),
            ClarificationAnswer(
                question_id="q_v2",
                action="provide",
                structured_value={"invalid_key": "SELECT * FROM missing_table"},
            ),
        ]
    )

    with pytest.raises(BatchValidationError):
        await submit_gate2_answers(
            db_session,
            company_code=company_code,
            connection_id=connection_id,
            run_id=run_id,
            submission=batch,
        )
    # Roll back transaction explicitly as route caller would
    await db_session.rollback()

    # Re-fetch rule1: verify it was NOT modified
    await db_session.refresh(rule1)
    assert rule1.governance_state == GovernanceState.PENDING_CLARIFICATION.value
    assert rule1.formula_sql is None


@pytest.mark.asyncio
async def test_gate2_all_domain_patchers(db_session):
    company_code = "COMP_TEST"
    connection_id = 1
    run_id = "run_all_domains_test"

    run = _create_test_run(
        id=3,
        company_code=company_code,
        connection_id=connection_id,
        run_id=run_id,
        workflow_state=WorkflowState.SEMANTIC_CLARIFICATION.value,
        current_gate=Gate.SEMANTIC_CLARIFICATION.value,
        current_round=1,
        schema_snapshot_json=json.dumps({
            "tables": {
                "orders": {"columns": [{"name": "id", "type": "INT"}, {"name": "amount", "type": "DECIMAL"}]},
                "customers": {"columns": [{"name": "id", "type": "INT"}]},
            }
        }),
    )
    db_session.add(run)

    # 1. Relationship
    rel = KBKnowledgeRelationship(
        id=501,
        company_code=company_code,
        connection_id=connection_id,
        run_id=run_id,
        record_key="rel:orders:customers",
        left_table="orders",
        left_column="customer_id",
        right_table="customers",
        right_column="id",
        governance_state=GovernanceState.PENDING_CLARIFICATION.value,
    )
    db_session.add(rel)

    # 2-9 Rules
    rules_data = [
        ("metric", "rule:metric:sales"),
        ("kpi", "rule:kpi:sales_target"),
        ("business_rule", "rule:br:discount"),
        ("glossary", "rule:glossary:arr"),
        ("mandatory_filter", "rule:filter:active"),
        ("derived_logic", "rule:derived:margin"),
        ("role_mapping", "rule:role:sales_rep"),
        ("flow", "rule:flow:order_fulfillment"),
    ]
    rule_objs = {}
    base_rule_id = 600
    for idx, (rtype, rkey) in enumerate(rules_data):
        r = KBKnowledgeRule(
            id=base_rule_id + idx,
            company_code=company_code,
            connection_id=connection_id,
            run_id=run_id,
            record_key=rkey,
            rule_type=rtype,
            rule_name=rkey.split(":")[-1],
            target_table="orders",
            governance_state=GovernanceState.PENDING_CLARIFICATION.value,
        )
        db_session.add(r)
        rule_objs[rtype] = r

    # B1 persists this type while Gate 2 routes it through the `flow` patcher.
    rule_objs["flow"].rule_type = "flow_state"

    await db_session.flush()

    # Queue rows
    q_rel = KBHitlQueue(
        id=701, company_code=company_code, connection_id=connection_id, run_id=run_id,
        gate=Gate.SEMANTIC_CLARIFICATION.value, round=1, question_id="q_rel", domain="relationship",
        linked_kind="relationship", linked_id=rel.id, status="pending", payload_json="{}",
    )
    q_metric = KBHitlQueue(
        id=702, company_code=company_code, connection_id=connection_id, run_id=run_id,
        gate=Gate.SEMANTIC_CLARIFICATION.value, round=1, question_id="q_metric", domain="metric",
        linked_kind="rule", linked_id=rule_objs["metric"].id, status="pending", payload_json="{}",
    )
    q_kpi = KBHitlQueue(
        id=703, company_code=company_code, connection_id=connection_id, run_id=run_id,
        gate=Gate.SEMANTIC_CLARIFICATION.value, round=1, question_id="q_kpi", domain="kpi",
        linked_kind="rule", linked_id=rule_objs["kpi"].id, status="pending", payload_json="{}",
    )
    q_br = KBHitlQueue(
        id=704, company_code=company_code, connection_id=connection_id, run_id=run_id,
        gate=Gate.SEMANTIC_CLARIFICATION.value, round=1, question_id="q_br", domain="business_rule",
        linked_kind="rule", linked_id=rule_objs["business_rule"].id, status="pending", payload_json="{}",
    )
    q_glossary = KBHitlQueue(
        id=705, company_code=company_code, connection_id=connection_id, run_id=run_id,
        gate=Gate.SEMANTIC_CLARIFICATION.value, round=1, question_id="q_glossary", domain="glossary",
        linked_kind="rule", linked_id=rule_objs["glossary"].id, status="pending", payload_json="{}",
    )
    q_filter = KBHitlQueue(
        id=706, company_code=company_code, connection_id=connection_id, run_id=run_id,
        gate=Gate.SEMANTIC_CLARIFICATION.value, round=1, question_id="q_filter", domain="mandatory_filter",
        linked_kind="rule", linked_id=rule_objs["mandatory_filter"].id, status="pending", payload_json="{}",
    )
    q_derived = KBHitlQueue(
        id=707, company_code=company_code, connection_id=connection_id, run_id=run_id,
        gate=Gate.SEMANTIC_CLARIFICATION.value, round=1, question_id="q_derived", domain="derived_logic",
        linked_kind="rule", linked_id=rule_objs["derived_logic"].id, status="pending", payload_json="{}",
    )
    q_role = KBHitlQueue(
        id=708, company_code=company_code, connection_id=connection_id, run_id=run_id,
        gate=Gate.SEMANTIC_CLARIFICATION.value, round=1, question_id="q_role", domain="role_mapping",
        linked_kind="rule", linked_id=rule_objs["role_mapping"].id, status="pending", payload_json="{}",
    )
    q_flow = KBHitlQueue(
        id=709, company_code=company_code, connection_id=connection_id, round=1, question_id="q_flow", domain="flow",
        run_id=run_id, gate=Gate.SEMANTIC_CLARIFICATION.value,
        linked_kind="rule", linked_id=rule_objs["flow"].id, status="pending",
        payload_json=json.dumps({"options": [{
            "option_id": "state_shipped",
            "value": {"process_name": "Order Fulfillment", "state": "Shipped", "transition": "Delivered"},
        }]}),
    )

    db_session.add_all([q_rel, q_metric, q_kpi, q_br, q_glossary, q_filter, q_derived, q_role, q_flow])
    await db_session.commit()

    batch = ClarificationAnswerBatch(
        answers=[
            ClarificationAnswer(
                question_id="q_rel",
                action="provide",
                structured_value={
                    "left_table": "orders", "left_column": "id",
                    "right_table": "customers", "right_column": "id",
                    "relationship_type": "MANY_TO_ONE"
                },
            ),
            ClarificationAnswer(
                question_id="q_metric",
                action="provide",
                structured_value={"corrected_formula_sql": "SUM(orders.amount)", "null_handling": "skip_nulls"},
            ),
            ClarificationAnswer(
                question_id="q_kpi",
                action="provide",
                structured_value={"linked_metric_record_key": "rule:metric:sales", "target_value": "1000000", "period": "monthly"},
            ),
            ClarificationAnswer(
                question_id="q_br",
                action="provide",
                structured_value={"condition": "orders.amount > 100", "outcome": "apply_discount", "scope": "sales"},
            ),
            ClarificationAnswer(
                question_id="q_glossary",
                action="provide",
                structured_value={"term": "ARR", "definition": "Annual Recurring Revenue", "synonyms": ["Recurring Revenue"]},
            ),
            ClarificationAnswer(
                question_id="q_filter",
                action="provide",
                structured_value={"condition": "orders.status = 'active'", "target_table": "orders", "scope": "active_orders"},
            ),
            ClarificationAnswer(
                question_id="q_derived",
                action="provide",
                structured_value={"expression_sql": "sales - cost", "referenced_keys": ["rule:metric:sales"], "target_table": "orders"},
            ),
            ClarificationAnswer(
                question_id="q_role",
                action="provide",
                structured_value={"role": "Sales Representative", "affected_tables": ["orders"], "affected_rule_keys": ["rule:metric:sales"]},
            ),
            ClarificationAnswer(
                question_id="q_flow",
                action="select",
                chosen_option_id="state_shipped",
            ),
        ]
    )

    result = await submit_gate2_answers(
        db_session,
        company_code=company_code,
        connection_id=connection_id,
        run_id=run_id,
        submission=batch,
    )
    await db_session.commit()

    assert result.answered_count == 9
    assert result.workflow_state == WorkflowState.SEGMENT_B2_RUNNING.value

    # Verify relationship updated
    await db_session.refresh(rel)
    assert rel.governance_state == GovernanceState.PENDING_APPROVAL.value
    assert rel.relationship_type == "MANY_TO_ONE"
    assert rel.source_claim_ids_json is not None

    # Verify rule rows updated
    for rtype, r_obj in rule_objs.items():
        await db_session.refresh(r_obj)
        expected = (
            GovernanceState.PENDING_APPROVAL.value
            if rtype == "metric"
            else GovernanceState.PENDING_APPROVAL.value
        )
        assert r_obj.governance_state == expected
        assert r_obj.source_claim_ids_json is not None
        if rtype != "metric":
            assert json.loads(r_obj.validation_json)["status"] == "accepted"


@pytest.mark.asyncio
async def test_gate2_needs_review_parks_rule_for_manual_owner(db_session):
    run = _create_test_run(
        id=40,
        company_code="COMP_TEST",
        connection_id=1,
        run_id="run_manual_review",
        workflow_state=WorkflowState.SEMANTIC_CLARIFICATION.value,
        current_gate=Gate.SEMANTIC_CLARIFICATION.value,
    )
    rule = KBKnowledgeRule(
        id=640,
        company_code="COMP_TEST",
        connection_id=1,
        run_id="run_manual_review",
        record_key="rule:flow_state:ticket",
        rule_type="flow_state",
        rule_name="Ticket lifecycle",
        governance_state=GovernanceState.PENDING_CLARIFICATION.value,
        approval_status=ApprovalStatus.PENDING_REVIEW.value,
    )
    question = KBHitlQueue(
        id=740,
        company_code="COMP_TEST",
        connection_id=1,
        run_id="run_manual_review",
        gate=Gate.SEMANTIC_CLARIFICATION.value,
        round=1,
        question_id="q_manual",
        domain="flow",
        linked_kind="rule",
        linked_id=640,
        status="pending",
        payload_json=json.dumps({"options": [{
            "option_id": "needs_review",
            "value": {"action": "needs_review"},
        }]}),
    )
    db_session.add_all([run, rule, question])
    await db_session.commit()

    await submit_gate2_answers(
        db_session,
        company_code="COMP_TEST",
        connection_id=1,
        run_id="run_manual_review",
        submission=ClarificationAnswerBatch(answers=[ClarificationAnswer(
            question_id="q_manual", action="select", chosen_option_id="needs_review"
        )]),
    )

    assert rule.governance_state == GovernanceState.PENDING_REVIEW_MANUAL.value
    assert json.loads(rule.validation_json)["status"] == "unvalidated"


@pytest.mark.asyncio
async def test_gate2_answer_reject_action(db_session):
    company_code = "COMP_TEST"
    connection_id = 1
    run_id = "run_reject_test"

    run = _create_test_run(
        id=4,
        company_code=company_code,
        connection_id=connection_id,
        run_id=run_id,
        workflow_state=WorkflowState.SEMANTIC_CLARIFICATION.value,
        current_gate=Gate.SEMANTIC_CLARIFICATION.value,
        current_round=1,
    )
    db_session.add(run)

    rule = KBKnowledgeRule(
        id=801,
        company_code=company_code,
        connection_id=connection_id,
        run_id=run_id,
        record_key="rule:metric:bad_metric",
        rule_type="metric",
        rule_name="bad_metric",
        governance_state=GovernanceState.PENDING_CLARIFICATION.value,
    )
    db_session.add(rule)
    await db_session.flush()

    q = KBHitlQueue(
        id=901,
        company_code=company_code,
        connection_id=connection_id,
        run_id=run_id,
        gate=Gate.SEMANTIC_CLARIFICATION.value,
        round=1,
        question_id="q_reject",
        domain="metric",
        linked_kind="rule",
        linked_id=rule.id,
        status="pending",
        payload_json="{}",
    )
    db_session.add(q)
    await db_session.commit()

    batch = ClarificationAnswerBatch(
        answers=[
            ClarificationAnswer(
                question_id="q_reject",
                action="reject",
            )
        ]
    )

    result = await submit_gate2_answers(
        db_session,
        company_code=company_code,
        connection_id=connection_id,
        run_id=run_id,
        submission=batch,
    )
    await db_session.commit()

    assert result.answered_count == 1
    await db_session.refresh(rule)
    assert rule.governance_state == GovernanceState.REJECTED.value
    assert rule.approval_status == ApprovalStatus.REJECTED.value


@pytest.mark.asyncio
async def test_gate2_rule_and_relationship_strict_pending_clarification_state(db_session):
    company_code = "COMP_TEST"
    connection_id = 1
    run_id = "run_strict_state_test"

    run = _create_test_run(
        id=5,
        company_code=company_code,
        connection_id=connection_id,
        run_id=run_id,
        workflow_state=WorkflowState.SEMANTIC_CLARIFICATION.value,
        current_gate=Gate.SEMANTIC_CLARIFICATION.value,
        current_round=1,
    )
    db_session.add(run)

    # Rule in pending_approval state (should be rejected by state check)
    rule = KBKnowledgeRule(
        id=802,
        company_code=company_code,
        connection_id=connection_id,
        run_id=run_id,
        record_key="rule:metric:approved_metric",
        rule_type="metric",
        rule_name="approved_metric",
        governance_state=GovernanceState.PENDING_APPROVAL.value,
    )
    db_session.add(rule)
    await db_session.flush()

    q = KBHitlQueue(
        id=902,
        company_code=company_code,
        connection_id=connection_id,
        run_id=run_id,
        gate=Gate.SEMANTIC_CLARIFICATION.value,
        round=1,
        question_id="q_invalid_state",
        domain="metric",
        linked_kind="rule",
        linked_id=rule.id,
        status="pending",
        payload_json="{}",
    )
    db_session.add(q)
    await db_session.commit()

    batch = ClarificationAnswerBatch(
        answers=[
            ClarificationAnswer(
                question_id="q_invalid_state",
                action="provide",
                structured_value={"corrected_formula_sql": "COUNT(*)"},
            )
        ]
    )

    with pytest.raises(BatchValidationError, match="expected 'pending_clarification'"):
        await submit_gate2_answers(
            db_session,
            company_code=company_code,
            connection_id=connection_id,
            run_id=run_id,
            submission=batch,
        )
