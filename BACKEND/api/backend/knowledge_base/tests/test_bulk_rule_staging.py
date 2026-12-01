from unittest.mock import AsyncMock, MagicMock

import pytest

from knowledge_base.governance.constants import ApprovalStatus, GovernanceState
from knowledge_base.governance.staging_service import bulk_upsert_rule_proposals
from knowledge_base.governance.utils import safe_json_loads
from models import KBKnowledgeRule


def _db_with_rows(rows):
    db = AsyncMock()
    result = MagicMock()
    result.scalars.return_value.all.return_value = rows
    db.execute = AsyncMock(return_value=result)
    db.add_all = MagicMock()
    db.flush = AsyncMock()
    return db


@pytest.mark.asyncio
async def test_bulk_rule_upsert_deduplicates_record_keys_and_merges_claims():
    db = _db_with_rows([])
    proposals = [
        {
            "record_key": "rule:metric:revenue:orders:-",
            "rule_type": "metric",
            "rule_name": "Revenue",
            "target_table": "orders",
            "formula_sql": "SUM(orders.amount)",
            "source_claim_ids": ["claim-a"],
        },
        {
            "record_key": "rule:metric:revenue:orders:-",
            "rule_type": "metric",
            "rule_name": "Revenue",
            "target_table": "orders",
            "formula_sql": "ROUND(SUM(orders.amount), 2)",
            "source_claim_ids": ["claim-b"],
        },
    ]

    rows = await bulk_upsert_rule_proposals(
        db,
        company_code="COMP1",
        connection_id=9,
        run_id="run-1",
        proposals=proposals,
    )

    assert len(rows) == 1
    added_rows = db.add_all.call_args.args[0]
    assert len(added_rows) == 1
    assert added_rows[0].formula_sql == "SUM(orders.amount)"
    assert safe_json_loads(added_rows[0].source_claim_ids_json) == ["claim-a", "claim-b"]
    db.flush.assert_awaited_once()


@pytest.mark.asyncio
async def test_bulk_rule_upsert_records_dedupe_audit_payload():
    db = _db_with_rows([])
    audit: dict = {}
    proposals = [
        {
            "record_key": "rule:role_semantics:manager:orders:manager_id",
            "rule_type": "role_semantics",
            "rule_name": "manager",
            "target_table": "orders",
            "source_claim_ids": ["a"],
        },
        {
            "record_key": "rule:role_semantics:manager:orders:manager_id",
            "rule_type": "role_semantics",
            "rule_name": "manager",
            "target_table": "orders",
            "source_claim_ids": ["b"],
        },
        {
            "record_key": "rule:flow_state:order_lifecycle:orders:-",
            "rule_type": "flow_state",
            "rule_name": "order_lifecycle",
            "target_table": "orders",
        },
    ]

    rows = await bulk_upsert_rule_proposals(
        db,
        company_code="COMP1",
        connection_id=9,
        run_id="run-1",
        proposals=proposals,
        dedupe_audit=audit,
    )

    assert len(rows) == 2
    assert audit["input_count"] == 3
    assert audit["unique_count"] == 2
    assert audit["dropped_count"] == 1
    assert audit["collapsed_keys"][0]["survivor_record_key"] == "rule:role_semantics:manager:orders:manager_id"


@pytest.mark.asyncio
async def test_bulk_rule_upsert_persists_description_and_business_context_from_evidence():
    db = _db_with_rows([])
    proposals = [
        {
            "record_key": "rule:flow_state:product catalog enrichment workflow:-:-",
            "rule_type": "flow_state",
            "rule_name": "Product catalog enrichment workflow",
            "evidence_json": {
                "structureddata": {
                    "flow_name": "Product catalog enrichment workflow",
                    "description": "Enriches SKUs with vendor attributes",
                    "business_context": "Catalog completeness before publish",
                    "primary_table": "products",
                    "status_column": "products.status",
                },
                "embeddingtext": "process flow: Product catalog enrichment workflow — Enriches SKUs",
            },
        }
    ]

    rows = await bulk_upsert_rule_proposals(
        db,
        company_code="COMP1",
        connection_id=9,
        run_id="run-1",
        proposals=proposals,
    )

    assert len(rows) == 1
    added = db.add_all.call_args.args[0][0]
    assert added.description == "Enriches SKUs with vendor attributes"
    assert added.business_context == "Catalog completeness before publish"
    assert added.null_handling is None


@pytest.mark.asyncio
async def test_bulk_rule_upsert_preserves_human_finalized_rule():
    existing = KBKnowledgeRule(
        company_code="COMP1",
        connection_id=9,
        run_id="run-1",
        record_key="rule:metric:revenue:orders:-",
        rule_type="metric",
        rule_name="Revenue",
        formula_sql="SUM(orders.net_amount)",
        approval_status=ApprovalStatus.APPROVED.value,
        governance_state=GovernanceState.APPROVED.value,
    )
    db = _db_with_rows([existing])

    rows = await bulk_upsert_rule_proposals(
        db,
        company_code="COMP1",
        connection_id=9,
        run_id="run-1",
        proposals=[
            {
                "record_key": existing.record_key,
                "rule_type": "metric",
                "rule_name": "Revenue",
                "formula_sql": "SUM(orders.amount)",
            }
        ],
    )

    assert rows == [existing]
    assert existing.formula_sql == "SUM(orders.net_amount)"
    db.add_all.assert_not_called()


@pytest.mark.asyncio
async def test_bulk_rule_upsert_rejects_missing_identity():
    with pytest.raises(KeyError, match="record_key"):
        await bulk_upsert_rule_proposals(
            _db_with_rows([]),
            company_code="COMP1",
            connection_id=9,
            run_id="run-1",
            proposals=[{"rule_type": "metric", "rule_name": "Revenue"}],
        )
