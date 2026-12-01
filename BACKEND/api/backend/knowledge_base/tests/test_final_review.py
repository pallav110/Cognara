"""
Unit tests for Task 3: Final Review Service & API Endpoints.
Tests review items collection, decision set validation, edit revalidation,
conflict handling, and transition to queued publication.
"""

import json
import pytest
from unittest.mock import AsyncMock, patch
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from models import (
    Base,
    KBHitlQueue,
    KBKnowledgeClaim,
    KBKnowledgeEntity,
    KBKnowledgeRelationship,
    KBKnowledgeRule,
    KBPipelineRun,
)
from knowledge_base.governance.constants import (
    ApprovalStatus,
    GovernanceState,
    WorkflowState,
)
from knowledge_base.governance.review_service import (
    ReviewConflictError,
    ReviewValidationError,
    _requires_business_confirmation,
    _rule_review_summary,
    build_review_items,
    has_unresolved_blockers,
    persist_final_review_snapshot,
    resolve_review_items_for_validation,
    submit_final_review,
    validate_complete_decision_set,
)
from knowledge_base.hitl.schemas import FinalReviewDecision, FinalReviewSubmission

_claim_counter = 5000

@event.listens_for(KBKnowledgeClaim, "before_insert")
def _auto_id_claim(mapper, connection, target):
    global _claim_counter
    if target.id is None:
        _claim_counter += 1
        target.id = _claim_counter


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


def _create_test_run(
    *,
    id: int = 1,
    company_code: str = "comp_test",
    connection_id: int = 101,
    run_id: str = "run_rev_100",
    workflow_state: str = WorkflowState.FINAL_REVIEW.value,
) -> KBPipelineRun:
    return KBPipelineRun(
        id=id,
        run_id=run_id,
        company_code=company_code,
        connection_id=connection_id,
        workflow_state=workflow_state,
        current_gate=None,
        current_round=1,
        schema_fingerprint="fp_rev123",
        schema_snapshot_json='{"tables": {"orders": {"table_name": "orders", "columns": [{"column_name": "id", "data_type": "INT"}, {"column_name": "amount", "data_type": "DECIMAL"}]}}}',
        document_manifest_json="[]",
    )


def _identity_evidence(*keys: str) -> str:
    return json.dumps({
        "technical_understanding": {
            "entity_identity_proposal": {"candidate_grain": list(keys or ("id",))},
        }
    })


@pytest.mark.asyncio
async def test_final_review_rejects_incomplete_metric_with_non_object_validation(db_session):
    run = _create_test_run(run_id="run_metric_contract")
    db_session.add(run)
    rule = KBKnowledgeRule(
        id=9001,
        company_code="comp_test",
        connection_id=101,
        run_id="run_metric_contract",
        record_key="rule:metric:incomplete",
        rule_type="metric",
        rule_name="Incomplete metric",
        formula_sql=None,
        validation_json="[]",
        approval_status=ApprovalStatus.PENDING_REVIEW.value,
        governance_state=GovernanceState.PENDING_APPROVAL.value,
    )
    db_session.add(rule)
    await db_session.flush()

    res = await submit_final_review(
        db_session,
        company_code="comp_test",
        connection_id=101,
        run_id="run_metric_contract",
        submission=FinalReviewSubmission(decisions=[
            FinalReviewDecision(record_key=rule.record_key, action="approve")
        ]),
    )
    assert res["state"] == WorkflowState.PUBLISH_QUEUED.value
    assert res["unconfirmed_count"] == 1
    assert rule.governance_state == GovernanceState.REJECTED.value
    assert rule.approval_status == ApprovalStatus.REJECTED.value


@pytest.mark.asyncio
async def test_build_review_items(db_session):
    run = _create_test_run()
    db_session.add(run)

    ent = KBKnowledgeEntity(
        id=1,
        company_code="comp_test",
        connection_id=101,
        run_id="run_rev_100",
        record_key="entity:orders",
        entity_type="table",
        table_name="orders",
        technical_description="Technical table orders.",
        business_description="Customer purchase orders",
        description_source="ai_proposal",
        description_confidence=0.8,
        business_name="Sales Orders",
        evidence_json=_identity_evidence("order_id"),
        approval_status=ApprovalStatus.PENDING_REVIEW.value,
        governance_state=GovernanceState.PENDING_APPROVAL.value,
    )
    rel = KBKnowledgeRelationship(
        id=1,
        company_code="comp_test",
        connection_id=101,
        run_id="run_rev_100",
        record_key="relationship:orders:cust_id:customers:id",
        left_table="orders",
        left_column="cust_id",
        right_table="customers",
        right_column="id",
        approval_status=ApprovalStatus.PENDING_REVIEW.value,
        governance_state=GovernanceState.PENDING_APPROVAL.value,
    )
    rule = KBKnowledgeRule(
        id=1,
        company_code="comp_test",
        connection_id=101,
        run_id="run_rev_100",
        record_key="rule:metric:total_sales",
        rule_type="metric",
        rule_name="total_sales",
        formula_sql="SUM(amount)",
        approval_status=ApprovalStatus.PENDING_REVIEW.value,
        governance_state=GovernanceState.PENDING_APPROVAL.value,
    )
    db_session.add_all([ent, rel, rule])
    await db_session.flush()

    items = await build_review_items(
        db_session,
        company_code="comp_test",
        connection_id=101,
        run_id="run_rev_100",
    )

    assert len(items) == 3
    domains = {item["domain"] for item in items}
    assert domains == {"entity", "relationship", "metric"}
    entity_item = next(item for item in items if item["domain"] == "entity")
    assert entity_item["display"]["title"] == "Sales orders"
    assert entity_item["display"]["summary"] == "Customer purchase orders"
    assert "technical_description" not in entity_item["proposed_fields"]


@pytest.mark.asyncio
async def test_incomplete_business_rule_is_visible_but_approval_is_blocked(db_session):
    run = _create_test_run(run_id="run_semantic_proposal")
    db_session.add(run)
    rule = KBKnowledgeRule(
        id=1201,
        company_code="comp_test",
        connection_id=101,
        run_id="run_semantic_proposal",
        record_key="rule:business_rule:cancelled-orders",
        rule_type="business_rule",
        rule_name="Exclude cancelled orders",
        description="Cancelled orders are excluded from reporting.",
        target_table="orders",
        evidence_json=json.dumps({"structureddata": {
            "affected_tables": ["orders"],
        }}),
        validation_json=json.dumps({"status": "proposal_pending_review"}),
        approval_status=ApprovalStatus.PENDING_REVIEW.value,
        governance_state=GovernanceState.PENDING_APPROVAL.value,
    )
    db_session.add(rule)
    await db_session.flush()

    items = await build_review_items(
        db_session,
        company_code="comp_test",
        connection_id=101,
        run_id="run_semantic_proposal",
    )

    assert len(items) == 1
    assert items[0]["domain"] == "business_rule"
    assert items[0]["approve_blocked"] is True
    assert "evidence" in items[0]["metric_contract_gaps"]
    assert "enforcement_mechanism" in items[0]["metric_contract_gaps"]
    assert items[0]["allowed_actions"] == ["edit", "reject"]


def test_business_safe_review_item_omits_technical_blobs():
    from knowledge_base.governance.review_service import business_safe_review_item

    safe = business_safe_review_item({
        "item_id": "item_rule_1",
        "record_key": "rule:flow_state:x",
        "domain": "flow_state",
        "record_kind": "rule",
        "review_reasons": ["business_rule"],
        "changed_fields": ["formula_sql"],
        "previous_version": None,
        "proposed_fields": {"name": "Support lifecycle"},
        "display": {"title": "Support lifecycle", "summary": "Business meaning", "kind": "Flow"},
        "authority_view": {
            "source_fact": "Document says unresolved",
            "ai_proposal": "AI guess",
            "approved_value": "Not approved yet.",
        },
        "evidence_claims": [{"sql": "SELECT 1"}],
        "validation": {"status": "accepted", "sql_safe": True},
        "resolution_history": {"answers": []},
        "allowed_actions": ["approve", "reject"],
        "status_label": "pending_approval",
    })

    assert safe["display"]["title"] == "Support lifecycle"
    assert safe["authority_view"]["source_fact"] == "Document says unresolved"
    assert safe["record_key"] == "rule:flow_state:x"
    assert "evidence_claims" not in safe
    assert "validation" not in safe
    assert "resolution_history" not in safe
    assert "changed_fields" not in safe


@pytest.mark.asyncio
async def test_unvalidated_flow_reaches_final_review_as_blocked_proposal(db_session):
    """Org-owned flow proposals stay visible; approve is blocked until validated."""
    run = _create_test_run()
    db_session.add(run)

    rule = KBKnowledgeRule(
        id=11,
        company_code="comp_test",
        connection_id=101,
        run_id="run_rev_100",
        record_key="rule:flow_state:product catalog enrichment workflow:-:-",
        rule_type="flow_state",
        rule_name="Product catalog enrichment workflow",
        description=None,
        target_table=None,
        target_column=None,
        formula_sql=None,
        aggregation=None,
        null_handling="COALESCE",
        business_context=None,
        approval_status=ApprovalStatus.PENDING_REVIEW.value,
        governance_state=GovernanceState.PENDING_APPROVAL.value,
        evidence_json="""{
            "structureddata": {
                "flow_name": "Product catalog enrichment workflow",
                "description": "Enriches product catalog SKUs with vendor attributes",
                "business_context": "Keeps storefront catalog complete before publish",
                "stages": [{"order": 1, "name": "Ingest", "is_terminal": false}],
                "terminal_states": ["PUBLISHED"],
                "primary_table": "products",
                "status_column": "products.status"
            }
        }""",
    )
    db_session.add(rule)
    await db_session.flush()

    items = await build_review_items(
        db_session,
        company_code="comp_test",
        connection_id=101,
        run_id="run_rev_100",
    )

    assert [item["domain"] for item in items] == ["flow_state"]
    assert items[0]["record_key"] == rule.record_key
    assert items[0]["approve_blocked"] is True
    assert items[0]["allowed_actions"] == ["edit", "reject"]
    assert items[0]["requires_business_confirmation"] is True


@pytest.mark.asyncio
async def test_submit_requires_explicit_reject_for_unvalidated_flow(db_session):
    """Hidden-no-more: submit completes when the visible blocked flow is rejected."""
    run = _create_test_run(run_id="run_flow_reject")
    ent = KBKnowledgeEntity(
        id=22,
        company_code="comp_test",
        connection_id=101,
        run_id="run_flow_reject",
        record_key="entity:orders",
        entity_type="table",
        table_name="orders",
        technical_description="Technical table orders.",
        business_description="Customer purchase orders",
        description_source="ai_proposal",
        description_confidence=0.8,
        evidence_json=_identity_evidence("order_id"),
        approval_status=ApprovalStatus.PENDING_REVIEW.value,
        governance_state=GovernanceState.PENDING_APPROVAL.value,
    )
    flow = KBKnowledgeRule(
        id=22,
        company_code="comp_test",
        connection_id=101,
        run_id="run_flow_reject",
        record_key="rule:flow_state:order status lifecycle:orders:status",
        rule_type="flow_state",
        rule_name="Order status lifecycle",
        approval_status=ApprovalStatus.PENDING_REVIEW.value,
        governance_state=GovernanceState.PENDING_APPROVAL.value,
    )
    db_session.add_all([run, ent, flow])
    await db_session.flush()

    with pytest.raises(ReviewValidationError) as exc:
        await submit_final_review(
            db_session,
            company_code="comp_test",
            connection_id=101,
            run_id="run_flow_reject",
            submission=FinalReviewSubmission(
                decisions=[FinalReviewDecision(record_key="entity:orders", action="approve")]
            ),
            actor_id=42,
        )
    assert "Incomplete review submission" in str(exc.value)
    assert flow.record_key in str(exc.value)

    res = await submit_final_review(
        db_session,
        company_code="comp_test",
        connection_id=101,
        run_id="run_flow_reject",
        submission=FinalReviewSubmission(
            decisions=[
                FinalReviewDecision(record_key="entity:orders", action="approve"),
                FinalReviewDecision(record_key=flow.record_key, action="reject"),
            ]
        ),
        actor_id=42,
    )
    assert res["state"] == WorkflowState.PUBLISH_QUEUED.value
    assert ent.approval_status == ApprovalStatus.APPROVED.value
    assert flow.approval_status == ApprovalStatus.REJECTED.value


@pytest.mark.asyncio
async def test_new_column_alone_does_not_create_final_review_item(db_session):
    run = _create_test_run(run_id="run_new_column")
    column = KBKnowledgeEntity(
        id=13,
        company_code="comp_test",
        connection_id=101,
        run_id="run_new_column",
        record_key="entity:column:orders:note",
        entity_type="column",
        table_name="orders",
        column_name="note",
        business_description="Order note",
        approval_status=ApprovalStatus.PENDING_REVIEW.value,
        governance_state=GovernanceState.PENDING_APPROVAL.value,
    )
    db_session.add_all([run, column])
    await db_session.flush()

    assert await build_review_items(
        db_session, company_code="comp_test", connection_id=101, run_id="run_new_column"
    ) == []


@pytest.mark.asyncio
async def test_parked_manual_rules_reach_final_review(db_session):
    """Submit requires parked rows; they must appear for every rule type."""
    run = _create_test_run(run_id="run_manual_rule")
    flow = KBKnowledgeRule(
        id=14,
        company_code="comp_test",
        connection_id=101,
        run_id="run_manual_rule",
        record_key="rule:flow_state:manual:-:-",
        rule_type="flow_state",
        rule_name="Manual lifecycle",
        validation_json='{"status":"accepted"}',
        approval_status=ApprovalStatus.PENDING_REVIEW.value,
        governance_state=GovernanceState.PENDING_REVIEW_MANUAL.value,
    )
    parked_filter = KBKnowledgeRule(
        id=15,
        company_code="comp_test",
        connection_id=101,
        run_id="run_manual_rule",
        record_key="rule:mandatory_filter:active_orders:orders:-",
        rule_type="mandatory_filter",
        rule_name="Active orders only",
        validation_json='{"status":"unvalidated"}',
        approval_status=ApprovalStatus.PENDING_REVIEW.value,
        governance_state=GovernanceState.PENDING_REVIEW_MANUAL.value,
    )
    parked_rel = KBKnowledgeRelationship(
        id=15,
        company_code="comp_test",
        connection_id=101,
        run_id="run_manual_rule",
        record_key="relationship:orders:cust_id:customers:id",
        left_table="orders",
        left_column="cust_id",
        right_table="customers",
        right_column="id",
        approval_status=ApprovalStatus.PENDING_REVIEW.value,
        governance_state=GovernanceState.PENDING_REVIEW_MANUAL.value,
    )
    db_session.add_all([run, flow, parked_filter, parked_rel])
    await db_session.flush()

    items = await build_review_items(
        db_session, company_code="comp_test", connection_id=101, run_id="run_manual_rule"
    )
    by_key = {item["record_key"]: item for item in items}
    assert set(by_key) == {flow.record_key, parked_filter.record_key, parked_rel.record_key}
    assert by_key[flow.record_key]["allowed_actions"] == ["approve", "edit", "reject"]
    assert by_key[parked_filter.record_key]["approve_blocked"] is True
    assert by_key[parked_filter.record_key]["allowed_actions"] == ["edit", "reject"]
    assert "reject" in by_key[parked_rel.record_key]["allowed_actions"]


@pytest.mark.asyncio
async def test_accepted_flow_reaches_final_review(db_session):
    run = _create_test_run(run_id="run_flow_accepted")
    rule = KBKnowledgeRule(
        id=12,
        company_code="comp_test",
        connection_id=101,
        run_id="run_flow_accepted",
        record_key="rule:flow_state:catalog:-:-",
        rule_type="flow_state",
        rule_name="Product catalog workflow",
        description="Keeps the product catalog ready for publication",
        validation_json='{"status":"accepted"}',
        approval_status=ApprovalStatus.PENDING_REVIEW.value,
        governance_state=GovernanceState.PENDING_APPROVAL.value,
    )
    db_session.add_all([run, rule])
    await db_session.flush()

    items = await build_review_items(
        db_session, company_code="comp_test", connection_id=101, run_id="run_flow_accepted"
    )

    assert [item["domain"] for item in items] == ["flow_state"]


def test_validate_complete_decision_set():
    staged = [
        {
            "item_id": "item_entity_1", "record_key": "entity:orders",
            "status_label": "pending_approval", "requires_business_confirmation": False,
            "provenance": "ddl",
        },
        {
            "item_id": "item_rule_1", "record_key": "rule:metric:total_sales",
            "status_label": "pending_approval", "requires_business_confirmation": True,
            "provenance": "ai",
        },
    ]

    # 1. Business-owned definitions require an explicit decision even when
    # technical candidates may be bulk-approved.
    partial_sub = [
        FinalReviewDecision(record_key="entity:orders", action="approve"),
    ]
    with pytest.raises(ReviewValidationError) as exc:
        validate_complete_decision_set(staged, partial_sub, autofill_missing=False)
    assert "Incomplete review submission" in str(exc.value)

    # Default behavior must not silently approve the metric.
    partial_sub_autofill = [
        FinalReviewDecision(record_key="entity:orders", action="approve"),
    ]
    with pytest.raises(ReviewValidationError):
        validate_complete_decision_set(staged, partial_sub_autofill)

    # Pure-DDL candidates still do not create a one-decision-per-column flow.
    technical_only = [staged[0]]
    technical_submission = []
    validate_complete_decision_set(technical_only, technical_submission)
    assert [decision.record_key for decision in technical_submission] == ["entity:orders"]

    # 2. Unknown key -> fails
    unknown_sub = [
        FinalReviewDecision(record_key="entity:orders", action="approve"),
        FinalReviewDecision(record_key="rule:metric:total_sales", action="approve"),
        FinalReviewDecision(record_key="rule:metric:unknown", action="approve"),
    ]
    with pytest.raises(ReviewValidationError) as exc:
        validate_complete_decision_set(staged, unknown_sub)
    assert "Unknown item" in str(exc.value)

    # 3. Duplicate key -> fails
    dup_sub = [
        FinalReviewDecision(record_key="entity:orders", action="approve"),
        FinalReviewDecision(record_key="entity:orders", action="reject"),
        FinalReviewDecision(record_key="rule:metric:total_sales", action="approve"),
    ]
    with pytest.raises(ReviewValidationError) as exc:
        validate_complete_decision_set(staged, dup_sub)
    assert "Duplicate review decision" in str(exc.value)

    # 4. Valid complete set -> passes
    valid_sub = [
        FinalReviewDecision(record_key="entity:orders", action="approve"),
        FinalReviewDecision(record_key="rule:metric:total_sales", action="reject"),
    ]
    validate_complete_decision_set(staged, valid_sub)


def test_business_confirmation_policy_keeps_only_org_logic_explicit():
    schema_metric = KBKnowledgeRule(
        rule_type="metric",
        rule_name="orders_record_count",
        evidence_json=json.dumps({"inference_source": "schema_baseline_count"}),
    )
    proposed_metric = KBKnowledgeRule(
        rule_type="metric",
        rule_name="total_amount",
        evidence_json=json.dumps({"inference_source": "schema_only_llm"}),
    )
    business_rule = KBKnowledgeRule(
        rule_type="business_rule",
        rule_name="completed_orders_only",
    )
    kpi = KBKnowledgeRule(
        rule_type="kpi_target",
        rule_name="monthly_target",
    )

    assert _requires_business_confirmation(schema_metric, ["metric_definition"]) is False
    assert _requires_business_confirmation(proposed_metric, ["metric_definition"]) is True
    assert _requires_business_confirmation(business_rule, ["business_rule"]) is True
    assert _requires_business_confirmation(kpi, ["kpi_definition"]) is True


@pytest.mark.asyncio
async def test_has_unresolved_blockers(db_session):
    run = _create_test_run()
    db_session.add(run)

    # Clean case
    blockers = await has_unresolved_blockers(
        db_session, company_code="comp_test", connection_id=101, run_id="run_rev_100"
    )
    assert blockers is False

    # Pending HITL Queue row -> blockers is True
    q_row = KBHitlQueue(
        id=1,
        company_code="comp_test",
        connection_id=101,
        run_id="run_rev_100",
        gate="semantic_clarification",
        question_id="q1",
        status="pending",
        blocking=1,
        payload_json="{}",
    )

    db_session.add(q_row)
    await db_session.flush()

    blockers = await has_unresolved_blockers(
        db_session, company_code="comp_test", connection_id=101, run_id="run_rev_100"
    )
    assert blockers is True


@pytest.mark.asyncio
async def test_resolve_review_items_skips_live_key_check_when_disabled(db_session, monkeypatch):
    from config import settings

    run = _create_test_run()
    snap_items = [{"record_key": "entity:orders", "item_id": "item_entity_1"}]
    persist_final_review_snapshot(run, items=snap_items, summary={}, status="ready")
    snap = json.loads(run.plan_json)["final_review_snapshot"]
    built_at = snap["built_at"]

    monkeypatch.setattr(settings, "KB_FINAL_REVIEW_SUBMIT_LIVE_KEY_CHECK", False)

    live_mock = AsyncMock(side_effect=AssertionError("live_review_record_keys should not run"))
    monkeypatch.setattr(
        "knowledge_base.governance.review_service.live_review_record_keys",
        live_mock,
    )

    submission = FinalReviewSubmission(decisions=[], snapshot_built_at=built_at)
    items = await resolve_review_items_for_validation(
        db_session,
        run=run,
        company_code="comp_test",
        connection_id=101,
        run_id="run_rev_100",
        submission=submission,
    )
    assert items == snap_items
    live_mock.assert_not_called()


@pytest.mark.asyncio
async def test_resolve_review_items_uses_live_key_check_when_enabled(db_session, monkeypatch):
    from config import settings

    run = _create_test_run()
    snap_items = [{"record_key": "entity:orders", "item_id": "item_entity_1"}]
    persist_final_review_snapshot(run, items=snap_items, summary={}, status="ready")
    snap = json.loads(run.plan_json)["final_review_snapshot"]
    built_at = snap["built_at"]

    monkeypatch.setattr(settings, "KB_FINAL_REVIEW_SUBMIT_LIVE_KEY_CHECK", True)

    live_mock = AsyncMock(return_value={"entity:orders"})
    monkeypatch.setattr(
        "knowledge_base.governance.review_service.live_review_record_keys",
        live_mock,
    )

    submission = FinalReviewSubmission(decisions=[], snapshot_built_at=built_at)
    items = await resolve_review_items_for_validation(
        db_session,
        run=run,
        company_code="comp_test",
        connection_id=101,
        run_id="run_rev_100",
        submission=submission,
    )
    assert items == snap_items
    live_mock.assert_awaited_once()


@pytest.mark.asyncio
async def test_submit_final_review_success(db_session):
    run = _create_test_run()
    db_session.add(run)

    ent = KBKnowledgeEntity(
        id=1,
        company_code="comp_test",
        connection_id=101,
        run_id="run_rev_100",
        record_key="entity:orders",
        entity_type="table",
        table_name="orders",
        technical_description="Technical table orders.",
        business_description="Customer purchase orders",
        description_source="ai_proposal",
        description_confidence=0.8,
        evidence_json=_identity_evidence("order_id"),
        approval_status=ApprovalStatus.PENDING_REVIEW.value,
        governance_state=GovernanceState.PENDING_APPROVAL.value,
    )
    rule = KBKnowledgeRule(
        id=1,
        company_code="comp_test",
        connection_id=101,
        run_id="run_rev_100",
        record_key="rule:metric:total_sales",
        rule_type="metric",
        rule_name="total_sales",
        formula_sql="SUM(amount)",
        approval_status=ApprovalStatus.PENDING_REVIEW.value,
        governance_state=GovernanceState.PENDING_APPROVAL.value,
    )
    db_session.add_all([ent, rule])
    await db_session.flush()

    submission = FinalReviewSubmission(
        decisions=[
            FinalReviewDecision(record_key="entity:orders", action="approve"),
            FinalReviewDecision(record_key="rule:metric:total_sales", action="reject"),
        ]
    )

    res = await submit_final_review(
        db_session,
        company_code="comp_test",
        connection_id=101,
        run_id="run_rev_100",
        submission=submission,
        actor_id=42,
    )

    assert res["state"] == WorkflowState.PUBLISH_QUEUED.value
    assert res["approved_count"] == 1
    assert res["rejected_count"] == 1
    assert run.workflow_state == WorkflowState.PUBLISH_QUEUED.value
    assert ent.approval_status == ApprovalStatus.APPROVED.value
    assert ent.approved_description == "Customer purchase orders"
    assert rule.approval_status == ApprovalStatus.REJECTED.value


@pytest.mark.asyncio
async def test_submit_final_review_bulk_upserts_claims_once(db_session):
    """Pass 2 persists decision claims in one bulk_upsert (Gate 1/2 HITL pattern)."""
    run = _create_test_run()
    db_session.add(run)

    ent = KBKnowledgeEntity(
        id=1,
        company_code="comp_test",
        connection_id=101,
        run_id="run_rev_100",
        record_key="entity:orders",
        entity_type="table",
        table_name="orders",
        technical_description="Technical table orders.",
        business_description="Customer purchase orders",
        description_source="ai_proposal",
        description_confidence=0.8,
        evidence_json=_identity_evidence("order_id"),
        approval_status=ApprovalStatus.PENDING_REVIEW.value,
        governance_state=GovernanceState.PENDING_APPROVAL.value,
    )
    rule = KBKnowledgeRule(
        id=1,
        company_code="comp_test",
        connection_id=101,
        run_id="run_rev_100",
        record_key="rule:metric:total_sales",
        rule_type="metric",
        rule_name="total_sales",
        formula_sql="SUM(amount)",
        approval_status=ApprovalStatus.PENDING_REVIEW.value,
        governance_state=GovernanceState.PENDING_APPROVAL.value,
    )
    db_session.add_all([ent, rule])
    await db_session.flush()

    submission = FinalReviewSubmission(
        decisions=[
            FinalReviewDecision(record_key="entity:orders", action="approve"),
            FinalReviewDecision(record_key="rule:metric:total_sales", action="reject"),
        ]
    )

    with patch(
        "knowledge_base.governance.review_service.bulk_upsert_claims",
        new_callable=AsyncMock,
    ) as bulk_mock:
        await submit_final_review(
            db_session,
            company_code="comp_test",
            connection_id=101,
            run_id="run_rev_100",
            submission=submission,
            actor_id=42,
        )
        bulk_mock.assert_awaited_once()
        claim_payloads = bulk_mock.call_args[0][1]
        assert len(claim_payloads) == 2


@pytest.mark.asyncio
async def test_submit_final_review_successful_edit_creates_user_claim(db_session):
    run = _create_test_run()
    entity = KBKnowledgeEntity(
        id=1,
        company_code="comp_test",
        connection_id=101,
        run_id="run_rev_100",
        record_key="entity:orders",
        entity_type="table",
        table_name="orders",
        business_name="Orders",
        technical_description="Technical table orders.",
        business_description="Customer purchase orders",
        description_source="ai_proposal",
        description_confidence=0.8,
        evidence_json=_identity_evidence("order_id"),
        approval_status=ApprovalStatus.PENDING_REVIEW.value,
        governance_state=GovernanceState.PENDING_APPROVAL.value,
    )
    db_session.add_all([run, entity])
    await db_session.flush()

    result = await submit_final_review(
        db_session,
        company_code="comp_test",
        connection_id=101,
        run_id="run_rev_100",
        submission=FinalReviewSubmission(
            decisions=[
                FinalReviewDecision(
                    record_key="entity:orders",
                    action="edit",
                    patch={"business_name": "Customer Orders"},
                )
            ]
        ),
        actor_id=42,
    )

    claims = db_session.sync.query(KBKnowledgeClaim).all()
    assert result["state"] == WorkflowState.PUBLISH_QUEUED.value
    assert result["edited_count"] == 1
    assert entity.business_name == "Customer Orders"
    assert entity.governance_state == GovernanceState.APPROVED.value
    assert len(claims) == 1
    assert claims[0].claim_type == "user_edit"
    assert claims[0].subject_key == "entity:orders"


@pytest.mark.asyncio
async def test_submit_final_review_wrong_state(db_session):
    run = _create_test_run(workflow_state=WorkflowState.SEMANTIC_CLARIFICATION.value)
    db_session.add(run)

    submission = FinalReviewSubmission(decisions=[])
    with pytest.raises(ReviewConflictError) as exc:
        await submit_final_review(
            db_session,
            company_code="comp_test",
            connection_id=101,
            run_id="run_rev_100",
            submission=submission,
        )
    assert "expected 'final_review'" in str(exc.value)


@pytest.mark.asyncio
async def test_submit_final_review_rejects_invalid_approve_rejected_item(db_session):
    run = _create_test_run()
    db_session.add(run)

    ent = KBKnowledgeEntity(
        id=1,
        company_code="comp_test",
        connection_id=101,
        run_id="run_rev_100",
        record_key="entity:orders",
        entity_type="table",
        table_name="orders",
        evidence_json=_identity_evidence("order_id"),
        approval_status=ApprovalStatus.REJECTED.value,
        governance_state=GovernanceState.REJECTED.value,
    )
    db_session.add(ent)
    await db_session.flush()

    submission = FinalReviewSubmission(
        decisions=[
            FinalReviewDecision(record_key="entity:orders", action="approve"),
        ]
    )

    with pytest.raises(ReviewValidationError) as exc:
        await submit_final_review(
            db_session,
            company_code="comp_test",
            connection_id=101,
            run_id="run_rev_100",
            submission=submission,
        )
    assert "rejected record" in str(exc.value).lower()
    assert ent.governance_state == GovernanceState.REJECTED.value


@pytest.mark.asyncio
async def test_submit_final_review_rejects_invalid_approve_validation_status(db_session):
    run = _create_test_run()
    db_session.add(run)

    rule = KBKnowledgeRule(
        id=1,
        company_code="comp_test",
        connection_id=101,
        run_id="run_rev_100",
        record_key="rule:metric:total_sales",
        rule_type="metric",
        rule_name="total_sales",
        formula_sql="SUM(invalid_col)",
        validation_json='{"status": "invalid", "errors": ["Unknown column"]}',
        approval_status=ApprovalStatus.PENDING_REVIEW.value,
        governance_state=GovernanceState.PENDING_APPROVAL.value,
    )
    db_session.add(rule)
    await db_session.flush()

    submission = FinalReviewSubmission(
        decisions=[
            FinalReviewDecision(record_key="rule:metric:total_sales", action="approve"),
        ]
    )

    res = await submit_final_review(
        db_session,
        company_code="comp_test",
        connection_id=101,
        run_id="run_rev_100",
        submission=submission,
    )
    assert res["state"] == WorkflowState.PUBLISH_QUEUED.value
    assert res["unconfirmed_count"] == 1
    assert rule.governance_state == GovernanceState.REJECTED.value
    assert rule.approval_status == ApprovalStatus.REJECTED.value


@pytest.mark.asyncio
async def test_submit_final_review_atomic_reopen_gate_no_partial_commits(db_session):
    run = _create_test_run()
    run.schema_snapshot_json = (
        '{"tables": {'
        '"orders": {"table_name": "orders", "columns": [{"column_name": "id", "data_type": "INT"}, {"column_name": "cust_id", "data_type": "INT"}]}, '
        '"customers": {"table_name": "customers", "columns": [{"column_name": "id", "data_type": "INT"}]}'
        '}}'
    )
    db_session.add(run)

    ent = KBKnowledgeEntity(
        id=1,
        company_code="comp_test",
        connection_id=101,
        run_id="run_rev_100",
        record_key="entity:orders",
        entity_type="table",
        table_name="orders",
        evidence_json=_identity_evidence("order_id"),
        approval_status=ApprovalStatus.PENDING_REVIEW.value,
        governance_state=GovernanceState.PENDING_APPROVAL.value,
    )
    rel = KBKnowledgeRelationship(
        id=1,
        company_code="comp_test",
        connection_id=101,
        run_id="run_rev_100",
        record_key="relationship:orders:cust_id:customers:id",
        left_table="orders",
        left_column="cust_id",
        right_table="customers",
        right_column="id",
        approval_status=ApprovalStatus.PENDING_REVIEW.value,
        governance_state=GovernanceState.PENDING_APPROVAL.value,
    )
    db_session.add_all([ent, rel])
    await db_session.flush()

    # Edit relationship with document origin -> triggers clarification_required (reopen_gate)
    submission = FinalReviewSubmission(
        decisions=[
            FinalReviewDecision(record_key="entity:orders", action="approve"),
            FinalReviewDecision(
                record_key="relationship:orders:cust_id:customers:id",
                action="edit",
                patch={
                    "left_table": "orders",
                    "left_column": "cust_id",
                    "right_table": "customers",
                    "right_column": "id",
                    "relationship_type": "INFERRED",
                    "origin": "document",
                },
            ),
        ]
    )

    res = await submit_final_review(
        db_session,
        company_code="comp_test",
        connection_id=101,
        run_id="run_rev_100",
        submission=submission,
    )

    assert res["state"] == WorkflowState.SEMANTIC_CLARIFICATION.value
    assert res["reopened"] is True
    # Ensure entity ent was NOT partially approved
    assert ent.governance_state == GovernanceState.PENDING_APPROVAL.value
    assert ent.approval_status == ApprovalStatus.PENDING_REVIEW.value
    assert run.workflow_state == WorkflowState.SEMANTIC_CLARIFICATION.value


@pytest.mark.asyncio
async def test_submit_final_review_invalid_edit_rejection_no_partial_commits(db_session):
    run = _create_test_run()
    db_session.add(run)

    ent = KBKnowledgeEntity(
        id=1,
        company_code="comp_test",
        connection_id=101,
        run_id="run_rev_100",
        record_key="entity:orders",
        entity_type="table",
        table_name="orders",
        evidence_json=_identity_evidence("order_id"),
        approval_status=ApprovalStatus.PENDING_REVIEW.value,
        governance_state=GovernanceState.PENDING_APPROVAL.value,
    )
    rule = KBKnowledgeRule(
        id=1,
        company_code="comp_test",
        connection_id=101,
        run_id="run_rev_100",
        record_key="rule:metric:total_sales",
        rule_type="metric",
        rule_name="total_sales",
        formula_sql="SUM(amount)",
        approval_status=ApprovalStatus.PENDING_REVIEW.value,
        governance_state=GovernanceState.PENDING_APPROVAL.value,
    )
    db_session.add_all([ent, rule])
    await db_session.flush()

    submission = FinalReviewSubmission(
        decisions=[
            FinalReviewDecision(record_key="entity:orders", action="approve"),
            FinalReviewDecision(
                record_key="rule:metric:total_sales",
                action="edit",
                patch={"formula_sql": "SUM(SELECT * FROM)"},
            ),
        ]
    )

    with pytest.raises(ReviewValidationError) as exc:
        await submit_final_review(
            db_session,
            company_code="comp_test",
            connection_id=101,
            run_id="run_rev_100",
            submission=submission,
        )

    assert "invalid" in str(exc.value).lower() or "formula" in str(exc.value).lower()
    # Ensure entity ent was NOT partially approved
    assert ent.governance_state == GovernanceState.PENDING_APPROVAL.value
    assert ent.approval_status == ApprovalStatus.PENDING_REVIEW.value


@pytest.mark.asyncio
async def test_submit_final_review_allows_approving_clarification_required_items(db_session):
    run = _create_test_run()
    db_session.add(run)

    rel = KBKnowledgeRelationship(
        id=1,
        company_code="comp_test",
        connection_id=101,
        run_id="run_rev_100",
        record_key="relationship:order_items:order_id:orders:order_id",
        left_table="order_items",
        left_column="order_id",
        right_table="orders",
        right_column="order_id",
        approval_status=ApprovalStatus.PENDING_REVIEW.value,
        governance_state=GovernanceState.PENDING_APPROVAL.value,
        validation_json='{"status": "clarification_required", "finding_code": "generic_key_without_discriminator"}',
    )
    db_session.add(rel)
    await db_session.flush()

    submission = FinalReviewSubmission(
        decisions=[
            FinalReviewDecision(record_key="relationship:order_items:order_id:orders:order_id", action="approve"),
        ]
    )

    res = await submit_final_review(
        db_session,
        company_code="comp_test",
        connection_id=101,
        run_id="run_rev_100",
        submission=submission,
    )

    assert res["state"] == WorkflowState.PUBLISH_QUEUED.value
    assert rel.governance_state == GovernanceState.APPROVED.value
    assert rel.approval_status == ApprovalStatus.APPROVED.value
    assert '"status": "accepted"' in rel.validation_json


@pytest.mark.asyncio
async def test_submit_final_review_blocks_type_incompatible_relationship(db_session):
    run = _create_test_run()
    run.schema_snapshot_json = json.dumps({
        "tables": {
            "oauth_clients": {"columns": [{"name": "user_id", "type": "VARCHAR(255)"}]},
            "oauth_users": {"columns": [{"name": "user_id", "type": "INT"}]},
        }
    })
    db_session.add(run)
    rel = KBKnowledgeRelationship(
        id=9,
        company_code="comp_test",
        connection_id=101,
        run_id="run_rev_100",
        record_key="relationship:oauth_clients:user_id:oauth_users:user_id",
        left_table="oauth_clients",
        left_column="user_id",
        right_table="oauth_users",
        right_column="user_id",
        approval_status=ApprovalStatus.PENDING_REVIEW.value,
        governance_state=GovernanceState.PENDING_APPROVAL.value,
    )
    db_session.add(rel)
    await db_session.flush()

    submission = FinalReviewSubmission(
        decisions=[
            FinalReviewDecision(record_key=rel.record_key, action="approve"),
        ]
    )
    res3 = await submit_final_review(
        db_session,
        company_code="comp_test",
        connection_id=101,
        run_id="run_rev_100",
        submission=submission,
    )
    assert res3["state"] == WorkflowState.PUBLISH_QUEUED.value
    assert res3["unconfirmed_count"] == 1
    assert rel.governance_state == GovernanceState.REJECTED.value
    assert rel.approval_status == ApprovalStatus.REJECTED.value


@pytest.mark.asyncio
async def test_submit_final_review_blocks_semantic_key_mismatch(db_session):
    run = _create_test_run()
    run.schema_snapshot_json = json.dumps({
        "tables": {
            "customer_reviews": {
                "columns": [
                    {"name": "review_text", "type": "TEXT"},
                    {"name": "review_id", "type": "VARCHAR(32)", "is_primary_key": True},
                ]
            },
            "order_reviews": {
                "columns": [
                    {"name": "review_id", "type": "VARCHAR(32)", "is_primary_key": True},
                ]
            },
        }
    })
    db_session.add(run)
    rel = KBKnowledgeRelationship(
        id=10,
        company_code="comp_test",
        connection_id=101,
        run_id="run_rev_100",
        record_key="relationship:customer_reviews:review_text:order_reviews:review_id",
        left_table="customer_reviews",
        left_column="review_text",
        right_table="order_reviews",
        right_column="review_id",
        approval_status=ApprovalStatus.PENDING_REVIEW.value,
        governance_state=GovernanceState.PENDING_APPROVAL.value,
    )
    db_session.add(rel)
    await db_session.flush()

    submission = FinalReviewSubmission(
        decisions=[
            FinalReviewDecision(record_key=rel.record_key, action="approve"),
        ]
    )
    res4 = await submit_final_review(
        db_session,
        company_code="comp_test",
        connection_id=101,
        run_id="run_rev_100",
        submission=submission,
    )
    assert res4["state"] == WorkflowState.PUBLISH_QUEUED.value
    assert res4["unconfirmed_count"] == 1
    assert rel.governance_state == GovernanceState.REJECTED.value
    assert rel.approval_status == ApprovalStatus.REJECTED.value


@pytest.mark.asyncio
async def test_stage6_omits_unchanged_prior_approved_record(db_session):
    run = _create_test_run(run_id="run_delta")
    prior = KBKnowledgeEntity(
        id=101,
        company_code="comp_test",
        connection_id=101,
        run_id="run_prior",
        record_key="entity:orders",
        entity_type="table",
        table_name="orders",
        business_name="Orders",
        business_description="Customer purchase orders",
        approved_description="Customer purchase orders",
        approval_status=ApprovalStatus.APPROVED.value,
        governance_state=GovernanceState.APPROVED.value,
        is_current=1,
        version=2,
    )
    current = KBKnowledgeEntity(
        id=102,
        company_code="comp_test",
        connection_id=101,
        run_id="run_delta",
        record_key="entity:orders",
        entity_type="table",
        table_name="orders",
        business_name="Orders",
        business_description="Customer purchase orders",
        approved_description="Customer purchase orders",
        approval_status=ApprovalStatus.PENDING_REVIEW.value,
        governance_state=GovernanceState.PENDING_APPROVAL.value,
        version=2,
    )
    db_session.add_all([run, prior, current])
    await db_session.flush()

    items = await build_review_items(
        db_session,
        company_code="comp_test",
        connection_id=101,
        run_id="run_delta",
    )

    assert items == []


@pytest.mark.asyncio
async def test_stage6_unsafe_relationship_has_no_approve_action(db_session):
    run = _create_test_run(run_id="run_unsafe")
    rel = KBKnowledgeRelationship(
        id=103,
        company_code="comp_test",
        connection_id=101,
        run_id="run_unsafe",
        record_key="relationship:unsafe",
        left_table="orders",
        left_column="amount",
        right_table="orders",
        right_column="id",
        validation_json=json.dumps({
            "status": "invalid",
            "finding_code": "semantic_key_mismatch",
            "flags": {
                "structural_valid": True,
                "semantic_valid": False,
                "approved": False,
                "sql_safe": False,
            },
        }),
        approval_status=ApprovalStatus.PENDING_REVIEW.value,
        governance_state=GovernanceState.PENDING_APPROVAL.value,
    )
    db_session.add_all([run, rel])
    await db_session.flush()

    items = await build_review_items(
        db_session,
        company_code="comp_test",
        connection_id=101,
        run_id="run_unsafe",
    )

    assert items == []


@pytest.mark.asyncio
async def test_stage6_rejected_kpi_is_not_returned_for_final_review(db_session):
    run = _create_test_run(run_id="run_rejected_kpi")
    rejected_kpi = KBKnowledgeRule(
        id=104,
        company_code="comp_test",
        connection_id=101,
        run_id="run_rejected_kpi",
        record_key="rule:kpi:rejected_margin",
        rule_type="kpi",
        rule_name="Rejected margin",
        description="A proposal rejected during business clarification.",
        approval_status=ApprovalStatus.REJECTED.value,
        governance_state=GovernanceState.REJECTED.value,
    )
    db_session.add_all([run, rejected_kpi])
    await db_session.flush()

    items = await build_review_items(
        db_session,
        company_code="comp_test",
        connection_id=101,
        run_id="run_rejected_kpi",
    )

    assert items == []


@pytest.mark.asyncio
async def test_stage6_live_endpoint_check_cannot_override_stored_unsafe_flags(db_session):
    run = _create_test_run(run_id="run_stored_unsafe")
    rel = KBKnowledgeRelationship(
        id=105,
        company_code="comp_test",
        connection_id=101,
        run_id="run_stored_unsafe",
        record_key="relationship:stored_unsafe",
        left_table="orders",
        left_column="id",
        right_table="orders",
        right_column="id",
        validation_json=json.dumps({
            "status": "accepted",
            "flags": {
                "structural_valid": True,
                "semantic_valid": False,
                "approved": False,
                "sql_safe": False,
            },
        }),
        approval_status=ApprovalStatus.PENDING_REVIEW.value,
        governance_state=GovernanceState.PENDING_APPROVAL.value,
    )
    db_session.add_all([run, rel])
    await db_session.flush()

    res = await submit_final_review(
        db_session,
        company_code="comp_test",
        connection_id=101,
        run_id="run_stored_unsafe",
        submission=FinalReviewSubmission(decisions=[
            FinalReviewDecision(record_key=rel.record_key, action="approve")
        ]),
        actor_id=42,
    )
    assert res["state"] == WorkflowState.PUBLISH_QUEUED.value
    assert res["unconfirmed_count"] == 1
    assert rel.governance_state == GovernanceState.REJECTED.value
    assert rel.approval_status == ApprovalStatus.REJECTED.value


@pytest.mark.asyncio
async def test_stage6_reject_records_reviewer_and_decision_claim(db_session):
    run = _create_test_run(run_id="run_reject_audit")
    entity = KBKnowledgeEntity(
        id=104,
        company_code="comp_test",
        connection_id=101,
        run_id="run_reject_audit",
        record_key="entity:reject_me",
        entity_type="table",
        table_name="reject_me",
        evidence_json=_identity_evidence("id"),
        approval_status=ApprovalStatus.PENDING_REVIEW.value,
        governance_state=GovernanceState.PENDING_APPROVAL.value,
    )
    db_session.add_all([run, entity])
    await db_session.flush()

    await submit_final_review(
        db_session,
        company_code="comp_test",
        connection_id=101,
        run_id="run_reject_audit",
        submission=FinalReviewSubmission(decisions=[
            FinalReviewDecision(record_key=entity.record_key, action="reject")
        ]),
        actor_id=42,
    )

    claim = db_session.sync.query(KBKnowledgeClaim).one()
    assert entity.approved_by == 42
    assert entity.approved_at is not None
    assert claim.claim_type == "final_review_decision"
    assert json.loads(entity.resolution_json)["final_review_decisions"][0]["action"] == "reject"


@pytest.mark.asyncio
async def test_parked_manual_review_metric_reaches_final_review_and_autofills_on_approval(db_session):
    run = _create_test_run(run_id="run_parked_metric")
    db_session.add(run)

    metric = KBKnowledgeRule(
        id=777,
        company_code="comp_test",
        connection_id=101,
        run_id="run_parked_metric",
        record_key="rule:metric:parked_revenue",
        rule_type="metric",
        rule_name="parked_revenue",
        target_table="orders",
        formula_sql="SUM(amount)",
        validation_json='{"status": "valid"}',
        approval_status=ApprovalStatus.PENDING_REVIEW.value,
        governance_state=GovernanceState.PENDING_REVIEW_MANUAL.value,
    )
    db_session.add(metric)
    await db_session.flush()

    items = await build_review_items(
        db_session,
        company_code="comp_test",
        connection_id=101,
        run_id="run_parked_metric",
    )

    assert len(items) == 1
    assert items[0]["record_key"] == "rule:metric:parked_revenue"
    assert items[0]["allowed_actions"] == ["approve", "edit", "reject"]

    result = await submit_final_review(
        db_session,
        company_code="comp_test",
        connection_id=101,
        run_id="run_parked_metric",
        submission=FinalReviewSubmission(
            decisions=[
                FinalReviewDecision(record_key="rule:metric:parked_revenue", action="approve")
            ]
        ),
        actor_id=101,
    )

    assert result["state"] == WorkflowState.PUBLISH_QUEUED.value
    assert result["approved_count"] == 1
    assert metric.governance_state == GovernanceState.APPROVED.value
    assert metric.approval_status == ApprovalStatus.APPROVED.value
    assert metric.base_entity == "orders"


@pytest.mark.asyncio
async def test_partial_review_submission_autofills_omitted_pending_items(db_session):
    run = _create_test_run(run_id="run_omitted_items")
    db_session.add(run)

    ent = KBKnowledgeEntity(
        id=201,
        company_code="comp_test",
        connection_id=101,
        run_id="run_omitted_items",
        record_key="entity:users",
        entity_type="table",
        table_name="users",
        evidence_json=_identity_evidence("user_id"),
        approval_status=ApprovalStatus.PENDING_REVIEW.value,
        governance_state=GovernanceState.PENDING_APPROVAL.value,
    )
    rel = KBKnowledgeRelationship(
        id=202,
        company_code="comp_test",
        connection_id=101,
        run_id="run_omitted_items",
        record_key="relationship:order_items:order_id:orders:order_id",
        left_table="order_items",
        left_column="order_id",
        right_table="orders",
        right_column="order_id",
        evidence_json=json.dumps({"origin": "ddl"}),
        approval_status=ApprovalStatus.PENDING_REVIEW.value,
        governance_state=GovernanceState.PENDING_APPROVAL.value,
    )
    db_session.add_all([ent, rel])
    await db_session.flush()

    # Submission only contains decision for 'entity:users', omitting the pure-DDL
    # relationship. Only DDL-provenance pending items may be bulk auto-approved.
    submission = FinalReviewSubmission(
        decisions=[
            FinalReviewDecision(record_key="entity:users", action="approve")
        ]
    )

    result = await submit_final_review(
        db_session,
        company_code="comp_test",
        connection_id=101,
        run_id="run_omitted_items",
        submission=submission,
        actor_id=42,
    )

    assert result["state"] == WorkflowState.PUBLISH_QUEUED.value
    assert result["approved_count"] == 2
    assert ent.approval_status == ApprovalStatus.APPROVED.value
    assert rel.approval_status == ApprovalStatus.APPROVED.value


def test_rule_review_summary_unique_when_description_technical():
    class _Rule:
        description = "SELECT SUM(order_total) FROM olist_orders"
        business_context = ""
        aggregation = "SUM"
        base_entity = "orders"
        entity_grain = "order_id"
        time_basis = "order_purchase_timestamp"

    revenue = _rule_review_summary(_Rule(), "Revenue", {"aggregation": "SUM", "base_entity": "orders"})
    orders = _rule_review_summary(_Rule(), "Order count", {"aggregation": "COUNT", "base_entity": "orders"})
    assert revenue != orders
    assert "Revenue" in revenue
    assert "Order count" in orders
