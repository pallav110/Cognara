"""§13 bulk reject and review surfacing."""
import json

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from models import Base, KBKnowledgeClaim

_claim_counter = 8000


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


from knowledge_base.governance.constants import ApprovalStatus, GovernanceState, WorkflowState
from knowledge_base.governance.final_review_surface import (
    compute_suggestion_fingerprint,
    expand_bulk_reject_submission,
    entity_should_surface_for_review,
    paginate_review_items,
    review_item_is_actionable_pending,
)
from knowledge_base.governance.review_service import (
    build_review_items,
    persist_final_review_snapshot,
    submit_final_review,
)
from knowledge_base.hitl.schemas import FinalReviewDecision, FinalReviewSubmission
from models import KBKnowledgeEntity, KBPipelineRun


def _create_test_run(run_id: str = "run_bulk") -> KBPipelineRun:
    return KBPipelineRun(
        id=99,
        run_id=run_id,
        company_code="comp_test",
        connection_id=101,
        workflow_state=WorkflowState.FINAL_REVIEW.value,
        current_gate=None,
        current_round=1,
        schema_fingerprint="fp_bulk",
        schema_snapshot_json='{"tables": {"keep": {}, "drop": {}}}',
        document_manifest_json="[]",
        plan_json="{}",
    )


def _identity_evidence(*keys: str) -> str:
    return json.dumps({
        "technical_understanding": {
            "entity_identity_proposal": {"candidate_grain": list(keys or ("id",))},
        }
    })


def test_compute_suggestion_fingerprint_stable():
    a = compute_suggestion_fingerprint(
        record_key="entity:column:t:c",
        review_reasons=["schema_measure_candidate"],
        provenance="deterministic",
    )
    b = compute_suggestion_fingerprint(
        record_key="entity:column:t:c",
        review_reasons=["schema_measure_candidate"],
        provenance="deterministic",
    )
    assert a == b


def test_entity_material_surface_skips_measure_column(monkeypatch):
    monkeypatch.setenv("KB_FINAL_REVIEW_SURFACE_MODE", "material")
    ent = type("E", (), {"entity_type": "column"})()
    assert not entity_should_surface_for_review(
        ent,
        review_reasons=["schema_measure_candidate"],
        provenance="deterministic",
        requires_business_confirmation=False,
    )
    assert entity_should_surface_for_review(
        ent,
        review_reasons=["entity_identity_or_grain"],
        provenance="deterministic",
        requires_business_confirmation=True,
    )


def test_paginate_review_items_orders_high_impact_first():
    items = [
        {"item_id": "a", "provenance": "ddl", "review_reasons": ["schema_measure_candidate"]},
        {"item_id": "b", "requires_business_confirmation": True, "provenance": "ai"},
    ]
    page, meta = paginate_review_items(items, batch_index=0, batch_size=1)
    assert len(page) == 1
    assert page[0]["item_id"] == "b"
    assert meta["total_batches"] == 2


def test_expand_bulk_reject_requires_confirmation():
    sub = FinalReviewSubmission(decisions=[], bulk_reject_pending=True, bulk_reject_confirmed=False)
    with pytest.raises(ValueError, match="bulk_reject_confirmed"):
        expand_bulk_reject_submission(
            sub,
            [{"item_id": "x", "allowed_actions": ["reject"], "status_label": "pending_approval"}],
            actor_id=1,
            run=_create_test_run(),
        )


def test_expand_bulk_reject_pending_skips_business_confirmation_by_default():
    items = [
        {
            "item_id": "item_entity_1",
            "record_key": "entity:a",
            "allowed_actions": ["approve", "reject"],
            "status_label": "pending_approval",
            "requires_business_confirmation": True,
        },
        {
            "item_id": "item_entity_2",
            "record_key": "entity:b",
            "allowed_actions": ["approve", "reject"],
            "status_label": "pending_approval",
            "requires_business_confirmation": False,
        },
    ]
    sub = FinalReviewSubmission(
        decisions=[],
        bulk_reject_pending=True,
        bulk_reject_confirmed=True,
        bulk_reject_reason="cleanup",
    )
    out = expand_bulk_reject_submission(sub, items, actor_id=9, run=_create_test_run())
    assert len(out.decisions) == 1
    assert out.decisions[0].item_id == "item_entity_2"
    assert out.decisions[0].action == "reject"


@pytest.mark.asyncio
async def test_bulk_reject_submit_rejects_and_stores_fingerprint(db_session, monkeypatch):
    monkeypatch.setenv("KB_FINAL_REVIEW_SURFACE_MODE", "all")
    run = _create_test_run("run_bulk_submit")
    db_session.add(run)
    ent_keep = KBKnowledgeEntity(
        id=501,
        company_code="comp_test",
        connection_id=101,
        run_id="run_bulk_submit",
        record_key="entity:keep",
        entity_type="table",
        table_name="keep",
        evidence_json=_identity_evidence("keep_id"),
        approval_status=ApprovalStatus.PENDING_REVIEW.value,
        governance_state=GovernanceState.PENDING_APPROVAL.value,
    )
    ent_drop = KBKnowledgeEntity(
        id=502,
        company_code="comp_test",
        connection_id=101,
        run_id="run_bulk_submit",
        record_key="entity:drop",
        entity_type="table",
        table_name="drop",
        evidence_json=_identity_evidence("drop_id"),
        approval_status=ApprovalStatus.PENDING_REVIEW.value,
        governance_state=GovernanceState.PENDING_APPROVAL.value,
    )
    db_session.add_all([ent_keep, ent_drop])
    await db_session.flush()

    review_items = await build_review_items(
        db_session, company_code="comp_test", connection_id=101, run_id="run_bulk_submit"
    )
    persist_final_review_snapshot(
        run,
        items=review_items,
        summary={"total": len(review_items), "actionable": len(review_items), "read_only": 0, "by_reason": {}},
    )
    built_at = json.loads(run.plan_json)["final_review_snapshot"]["built_at"]

    submission = FinalReviewSubmission(
        decisions=[FinalReviewDecision(item_id="item_entity_501", action="approve")],
        snapshot_built_at=built_at,
        bulk_reject_item_ids=["item_entity_502"],
        bulk_reject_confirmed=True,
        bulk_reject_reason="test bulk",
    )
    result = await submit_final_review(
        db_session,
        company_code="comp_test",
        connection_id=101,
        run_id="run_bulk_submit",
        submission=submission,
        actor_id=7,
    )
    assert result["state"] == WorkflowState.PUBLISH_QUEUED.value
    assert ent_keep.approval_status == ApprovalStatus.APPROVED.value
    assert ent_drop.approval_status == ApprovalStatus.REJECTED.value
    res_drop = json.loads(ent_drop.resolution_json or "{}")
    assert res_drop.get("rejection_fingerprint")


@pytest.mark.asyncio
async def test_build_review_items_default_surface_mode_all_unchanged(db_session):
    """Default surface mode (all) must not drop grain-review entities."""
    run = _create_test_run("run_surface_all")
    ent = KBKnowledgeEntity(
        id=601,
        company_code="comp_test",
        connection_id=101,
        run_id="run_surface_all",
        record_key="entity:orders",
        entity_type="table",
        table_name="orders",
        evidence_json=_identity_evidence("order_id"),
        approval_status=ApprovalStatus.PENDING_REVIEW.value,
        governance_state=GovernanceState.PENDING_APPROVAL.value,
    )
    db_session.add_all([run, ent])
    await db_session.flush()
    items = await build_review_items(
        db_session, company_code="comp_test", connection_id=101, run_id="run_surface_all"
    )
    assert len(items) >= 1


def test_review_item_is_actionable_pending():
    assert review_item_is_actionable_pending(
        {"allowed_actions": ["reject"], "status_label": "pending_approval"}
    )
    assert not review_item_is_actionable_pending(
        {"allowed_actions": [], "status_label": "pending_approval"}
    )
