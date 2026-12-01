"""DDL-only auto-publish of pure-schema final reviews (Phases 1/3/5)."""
import json
import pytest
from unittest.mock import AsyncMock, patch
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from models import Base, KBKnowledgeEntity, KBKnowledgeRelationship, KBPipelineRun
from knowledge_base.governance.constants import (
    ApprovalStatus,
    GovernanceState,
    WorkflowState,
)
from knowledge_base.governance.review_service import ReviewValidationError, submit_final_review
from knowledge_base.hitl.schemas import FinalReviewDecision, FinalReviewSubmission

# Reuse the in-memory sqlite harness from test_final_review (also registers the
# KBKnowledgeClaim id auto-assignment listener).
from knowledge_base.tests import test_final_review as _tf

_MockAsyncSession = _tf.MockAsyncSession
_create_test_run = _tf._create_test_run


@pytest.fixture
def db_session():
    engine = create_engine("sqlite:///:memory:", echo=False)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    session = Session()
    mock_async = _MockAsyncSession(session)
    yield mock_async
    session.close()


def _declared_fk_relationship(run_id: str, rec_key: str, *, rel_id: int = 1) -> KBKnowledgeRelationship:
    """A pure-DDL relationship: declared foreign key with no inference."""
    return KBKnowledgeRelationship(
        id=rel_id,
        company_code="comp_test",
        connection_id=101,
        run_id=run_id,
        record_key=rec_key,
        left_table="order_items",
        left_column="order_id",
        right_table="orders",
        right_column="order_id",
        evidence_json=json.dumps({"origin": "ddl", "edge_type": "FK", "confidence": 0.98}),
        approval_status=ApprovalStatus.PENDING_REVIEW.value,
        governance_state=GovernanceState.PENDING_APPROVAL.value,
    )


def _heuristic_relationship(run_id: str, rec_key: str, *, rel_id: int = 1) -> KBKnowledgeRelationship:
    """A deterministic-inferred relationship (name matching, no declared FK)."""
    return KBKnowledgeRelationship(
        id=rel_id,
        company_code="comp_test",
        connection_id=101,
        run_id=run_id,
        record_key=rec_key,
        left_table="order_items",
        left_column="order_id",
        right_table="orders",
        right_column="order_id",
        evidence_json=json.dumps({"origin": "heuristic", "edge_type": "INFERRED", "confidence": 0.72}),
        approval_status=ApprovalStatus.PENDING_REVIEW.value,
        governance_state=GovernanceState.PENDING_APPROVAL.value,
    )


def _identity_table_entity(run_id: str, rec_key: str) -> KBKnowledgeEntity:
    """A deterministic table proposal: identity/grain proposal, no AI conflict."""
    return KBKnowledgeEntity(
        id=9102,
        company_code="comp_test",
        connection_id=101,
        run_id=run_id,
        record_key=rec_key,
        entity_type="table",
        table_name="orders",
        technical_description="Orders table.",
        evidence_json=json.dumps({
            "technical_understanding": {
                "entity_identity_proposal": {"candidate_grain": ["order_id"]},
            }
        }),
        approval_status=ApprovalStatus.PENDING_REVIEW.value,
        governance_state=GovernanceState.PENDING_APPROVAL.value,
    )


def _source_conflict_entity(run_id: str, rec_key: str) -> KBKnowledgeEntity:
    """An AI-conflicted entity proposal: source says one thing, LLM another."""
    return KBKnowledgeEntity(
        id=9103,
        company_code="comp_test",
        connection_id=101,
        run_id=run_id,
        record_key=rec_key,
        entity_type="table",
        table_name="orders",
        technical_description="Orders table.",
        evidence_json=json.dumps({"source_ai_conflict": True}),
        approval_status=ApprovalStatus.PENDING_REVIEW.value,
        governance_state=GovernanceState.PENDING_APPROVAL.value,
    )


@pytest.mark.asyncio
async def test_ddl_only_auto_publish_approves_declared_fk_set(db_session):
    """A review set made purely of declared-FK relationships publishes without a human."""
    run = _create_test_run(run_id="run_auto_ddl")
    db_session.add(run)
    rel = _declared_fk_relationship("run_auto_ddl", "relationship:order_items:order_id:orders:order_id")
    db_session.add(rel)
    await db_session.flush()

    res = await submit_final_review(
        db_session,
        company_code="comp_test",
        connection_id=101,
        run_id="run_auto_ddl",
        submission=FinalReviewSubmission(decisions=[]),
        auto_approve_ddl_only=True,
    )

    assert res["state"] == WorkflowState.PUBLISH_QUEUED.value
    assert res["auto_approved"] is True
    assert rel.approval_status == ApprovalStatus.APPROVED.value
    assert rel.governance_state == GovernanceState.APPROVED.value


@pytest.mark.asyncio
async def test_ddl_only_auto_publish_skips_when_deterministic_item_present(db_session):
    """Deterministic-inferred knowledge keeps the run in FINAL_REVIEW for a human."""
    run = _create_test_run(run_id="run_auto_det_skip")
    db_session.add(run)
    ent = _identity_table_entity("run_auto_det_skip", "entity:table:orders")
    db_session.add(ent)
    await db_session.flush()

    res = await submit_final_review(
        db_session,
        company_code="comp_test",
        connection_id=101,
        run_id="run_auto_det_skip",
        submission=FinalReviewSubmission(decisions=[]),
        auto_approve_ddl_only=True,
    )

    assert res["state"] == WorkflowState.FINAL_REVIEW.value
    assert res["auto_approved"] is False
    assert ent.governance_state == GovernanceState.PENDING_APPROVAL.value


@pytest.mark.asyncio
async def test_ddl_only_auto_publish_skips_when_ai_item_present(db_session):
    """AI-suggested knowledge keeps the run in FINAL_REVIEW for a human."""
    run = _create_test_run(run_id="run_auto_ai_skip")
    db_session.add(run)
    ent = _source_conflict_entity("run_auto_ai_skip", "entity:table:orders")
    db_session.add(ent)
    await db_session.flush()

    res = await submit_final_review(
        db_session,
        company_code="comp_test",
        connection_id=101,
        run_id="run_auto_ai_skip",
        submission=FinalReviewSubmission(decisions=[]),
        auto_approve_ddl_only=True,
    )

    assert res["state"] == WorkflowState.FINAL_REVIEW.value
    assert res["auto_approved"] is False
    assert ent.governance_state == GovernanceState.PENDING_APPROVAL.value


@pytest.mark.asyncio
async def test_ddl_only_auto_publish_mixed_ddl_and_deterministic_stays_in_review(db_session):
    """A declared-FK plus one deterministic item is never bulk-approved."""
    run = _create_test_run(run_id="run_auto_mixed")
    db_session.add(run)
    rel = _declared_fk_relationship("run_auto_mixed", "relationship:order_items:order_id:orders:order_id")
    ent = _identity_table_entity("run_auto_mixed", "entity:table:orders")
    db_session.add_all([rel, ent])
    await db_session.flush()

    res = await submit_final_review(
        db_session,
        company_code="comp_test",
        connection_id=101,
        run_id="run_auto_mixed",
        submission=FinalReviewSubmission(decisions=[]),
        auto_approve_ddl_only=True,
    )

    assert res["state"] == WorkflowState.FINAL_REVIEW.value
    assert res["auto_approved"] is False
    assert rel.governance_state == GovernanceState.PENDING_APPROVAL.value


@pytest.mark.asyncio
async def test_ddl_only_auto_publish_rejects_explicit_decisions(db_session):
    """auto_approve_ddl_only is only valid with an empty decision set."""
    run = _create_test_run(run_id="run_auto_explicit")
    db_session.add(run)
    rel = _declared_fk_relationship("run_auto_explicit", "relationship:order_items:order_id:orders:order_id")
    db_session.add(rel)
    await db_session.flush()

    with pytest.raises(ReviewValidationError):
        await submit_final_review(
            db_session,
            company_code="comp_test",
            connection_id=101,
            run_id="run_auto_explicit",
            submission=FinalReviewSubmission(decisions=[
                FinalReviewDecision(record_key=rel.record_key, action="approve")
            ]),
            auto_approve_ddl_only=True,
        )
    assert rel.governance_state == GovernanceState.PENDING_APPROVAL.value


@pytest.mark.asyncio
async def test_build_review_items_carries_provenance_tags(db_session):
    """Every final-review item exposes a read-only 'provenance' tag."""
    from knowledge_base.governance.review_service import build_review_items

    run = _create_test_run(run_id="run_prov")
    db_session.add(run)
    ent_det = _identity_table_entity("run_prov", "entity:table:orders")
    ent_ai = _source_conflict_entity("run_prov", "entity:table:customers")
    rel_ddl = _declared_fk_relationship("run_prov", "relationship:order_items:order_id:orders:order_id", rel_id=1)
    rel_heur = _heuristic_relationship("run_prov", "relationship:order_items:order_id:products:id", rel_id=2)
    db_session.add_all([ent_det, ent_ai, rel_ddl, rel_heur])
    await db_session.flush()

    items = await build_review_items(
        db_session, company_code="comp_test", connection_id=101, run_id="run_prov",
    )

    tags = {item["record_key"]: item["provenance"] for item in items}
    assert tags["entity:table:orders"] == "deterministic"
    assert tags["entity:table:customers"] == "ai"
    assert tags["relationship:order_items:order_id:orders:order_id"] == "ddl"
    assert tags["relationship:order_items:order_id:products:id"] == "deterministic"
    assert all(item.get("provenance") for item in items)


@pytest.mark.asyncio
async def test_governed_b2_auto_publish_helper_returns_false_when_non_ddl_item(db_session, monkeypatch):
    """The B2 auto-publish hook is a no-op (False) when a deterministic item exists."""
    from knowledge_base.orchestrator.governed_jobs import _auto_publish_ddl_only_review

    run = _create_test_run(run_id="run_auto_helper")
    db_session.add(run)
    ent = _identity_table_entity("run_auto_helper", "entity:table:orders")
    db_session.add(ent)
    await db_session.flush()

    result = await _auto_publish_ddl_only_review(
        db_session,
        company_code="comp_test",
        connection_id=101,
        run_id="run_auto_helper",
    )

    assert result is False
    assert ent.governance_state == GovernanceState.PENDING_APPROVAL.value


@pytest.mark.asyncio
async def test_governed_b2_auto_publish_helper_publishes_ddl_run(db_session, monkeypatch):
    """The B2 auto-publish hook publishes a pure-DDL run and dispatches Segment C."""
    from knowledge_base.orchestrator.governed_jobs import _auto_publish_ddl_only_review

    run = _create_test_run(run_id="run_auto_helper_ok")
    db_session.add(run)
    rel = _declared_fk_relationship("run_auto_helper_ok", "relationship:order_items:order_id:orders:order_id")
    db_session.add(rel)
    await db_session.flush()

    with patch(
        "services.job_dispatcher.dispatch_kb_segment_c",
        new=AsyncMock(return_value={"status": "queued"}),
    ) as mock_dispatch:
        result = await _auto_publish_ddl_only_review(
            db_session,
            company_code="comp_test",
            connection_id=101,
            run_id="run_auto_helper_ok",
        )

    assert result is True
    assert run.workflow_state == WorkflowState.PUBLISH_QUEUED.value
    assert rel.approval_status == ApprovalStatus.APPROVED.value
    mock_dispatch.assert_awaited_once_with(run_id="run_auto_helper_ok")