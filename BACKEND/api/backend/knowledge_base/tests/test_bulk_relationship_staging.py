from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest
from sqlalchemy.exc import OperationalError

from knowledge_base.governance.constants import ApprovalStatus, GovernanceState
from knowledge_base.governance.staging_service import (
    bulk_stage_relationship_bundle,
    bulk_upsert_relationship_proposals,
)
from knowledge_base.governance.utils import safe_json_loads
from models import KBKnowledgeRelationship


def _empty_result():
    result = Mock()
    result.scalars.return_value.all.return_value = []
    return result


def _relationship_proposal(record_key: str):
    return {
        "record_key": record_key,
        "left_table": "orders",
        "left_column": "customer_id",
        "right_table": "customers",
        "right_column": "id",
        "relationship_type": "INFERRED",
        "confidence_score": 0.9,
        "governance_state": GovernanceState.PENDING_APPROVAL.value,
        "approval_status": ApprovalStatus.PENDING_REVIEW.value,
        "source_claim_ids_json": [f"claim:{record_key}"],
    }


@pytest.mark.asyncio
async def test_bulk_relationship_upsert_deduplicates_record_keys():
    db = Mock()
    db.execute = AsyncMock(return_value=_empty_result())
    db.flush = AsyncMock()
    db.commit = AsyncMock()
    db.rollback = AsyncMock()
    db.add_all = Mock()

    rows = await bulk_upsert_relationship_proposals(
        db,
        company_code="ACME",
        connection_id=10,
        run_id="run_1",
        proposals=[
            _relationship_proposal("rel:a"),
            _relationship_proposal("rel:a"),
        ],
        commit_each_batch=True,
    )

    assert len(rows) == 1
    assert len(db.add_all.call_args.args[0]) == 1
    db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_bulk_relationship_batch_retries_lock_wait_timeout():
    db = Mock()
    db.execute = AsyncMock(side_effect=[_empty_result(), _empty_result()])
    db.flush = AsyncMock(
        side_effect=[
            OperationalError("INSERT", {}, Exception(1205, "Lock wait timeout exceeded")),
            None,
        ]
    )
    db.commit = AsyncMock()
    db.rollback = AsyncMock()
    db.add_all = Mock()

    with patch(
        "knowledge_base.governance.staging_service.asyncio.sleep",
        new_callable=AsyncMock,
    ) as sleep:
        rows = await bulk_upsert_relationship_proposals(
            db,
            company_code="ACME",
            connection_id=10,
            run_id="run_1",
            proposals=[_relationship_proposal("rel:a")],
            commit_each_batch=True,
        )

    assert len(rows) == 1
    assert db.rollback.await_count == 1
    sleep.assert_awaited_once_with(0.5)


@pytest.mark.asyncio
async def test_bulk_stage_relationship_bundle_links_claims_to_relationships():
    rel_row = KBKnowledgeRelationship(
        id=42,
        company_code="ACME",
        connection_id=10,
        run_id="run_1",
        record_key="rel:a",
        left_table="orders",
        left_column="customer_id",
        right_table="customers",
        right_column="id",
        relationship_type="INFERRED",
        confidence_score=0.9,
        approval_status=ApprovalStatus.PENDING_REVIEW.value,
        governance_state=GovernanceState.PENDING_APPROVAL.value,
        is_recommended=1,
        is_current=0,
        version=1,
        join_type="INNER",
    )

    with patch(
        "knowledge_base.governance.claim_service.bulk_upsert_claims",
        new_callable=AsyncMock,
    ) as bulk_claims, patch(
        "knowledge_base.governance.staging_service.bulk_upsert_relationship_proposals",
        new_callable=AsyncMock,
        return_value=[rel_row],
    ) as bulk_rels, patch(
        "knowledge_base.governance.claim_service.bulk_link_claims_to_records",
        new_callable=AsyncMock,
        return_value=1,
    ) as bulk_links:
        rel_by_key = await bulk_stage_relationship_bundle(
            MagicMock(),
            company_code="ACME",
            connection_id=10,
            run_id="run_1",
            claims=[{
                "claim_id": "claim:rel:a",
                "claim_type": "relationship",
                "subject_key": "rel:a",
                "source_kind": "agent_proposal",
                "claim_text": "orders.customer_id joins customers.id",
            }],
            relationships=[_relationship_proposal("rel:a")],
        )

    assert rel_by_key["rel:a"].id == 42
    bulk_claims.assert_awaited_once()
    bulk_rels.assert_awaited_once()
    bulk_links.assert_awaited_once()
    link_payload = bulk_links.await_args.kwargs["links"]
    assert link_payload == [{
        "claim_id": "claim:rel:a",
        "linked_kind": "relationship",
        "linked_id": 42,
    }]


@pytest.mark.asyncio
async def test_bulk_relationship_upsert_persists_source_claim_ids_json():
    db = Mock()
    db.execute = AsyncMock(return_value=_empty_result())
    db.flush = AsyncMock()
    db.commit = AsyncMock()
    db.rollback = AsyncMock()
    db.add_all = Mock()

    rows = await bulk_upsert_relationship_proposals(
        db,
        company_code="ACME",
        connection_id=10,
        run_id="run_1",
        proposals=[_relationship_proposal("rel:a")],
    )

    added = db.add_all.call_args.args[0][0]
    assert safe_json_loads(added.source_claim_ids_json) == ["claim:rel:a"]
    assert rows[0].record_key == "rel:a"
