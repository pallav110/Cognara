"""Unit tests for Waves A–C critical KB pipeline fixes."""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from knowledge_base.agents.categorical_profiler import is_eligible_column
from knowledge_base.governance.answer_normalizer import looks_like_sql_formula
from knowledge_base.governance.description_authority import resolve_description
from knowledge_base.governance.review_service import business_safe_review_item
from knowledge_base.governance.schema_catalog import SchemaCatalog


def test_looks_like_sql_rejects_english_kpi_labels():
    assert looks_like_sql_formula("Purchase Revenue") is False
    assert looks_like_sql_formula("Total Orders") is False
    assert looks_like_sql_formula("SUM(purchases.total_amount)") is True
    assert looks_like_sql_formula("COUNT(*)") is True


def test_llm_hypothesis_beats_physical_name():
    resolved = resolve_description(
        physical_name="order_id",
        llm_hypothesis="Unique identifier for a purchase order",
    )
    assert resolved.source == "llm_hypothesis"
    assert resolved.confidence == 0.45
    assert "purchase" in resolved.text.lower()


def test_categorical_allows_code_and_status_int():
    assert is_eligible_column({
        "name": "country_code",
        "type": "varchar(8)",
        "is_primary": False,
        "is_foreign": False,
    })
    assert is_eligible_column({
        "name": "rating",
        "type": "int",
        "is_primary": False,
        "is_foreign": False,
    })
    assert not is_eligible_column({
        "name": "quantity",
        "type": "int",
        "is_primary": False,
        "is_foreign": False,
    })


def test_schema_catalog_reads_is_primary_and_table_pk():
    catalog = SchemaCatalog.from_snapshot({
        "dialect": "mysql",
        "tables": {
            "purchases": {
                "primary_key": ["purchase_id"],
                "columns": [
                    {"name": "purchase_id", "type": "bigint", "is_primary": True},
                    {"name": "order_id", "type": "varchar", "is_primary": False},
                ],
            }
        },
    })
    table = catalog.tables["purchases"]
    assert table.columns["purchase_id"].is_primary_key is True


def test_business_safe_review_keeps_contract_gaps():
    safe = business_safe_review_item({
        "item_id": "item_rule_1",
        "record_key": "rule:metric:x",
        "domain": "metric",
        "record_kind": "rule",
        "proposed_fields": {
            "name": "Revenue",
            "formula_sql": "SUM(purchases.total_amount)",
            "aggregation": "SUM",
            "null_handling": "skip_nulls",
        },
        "metric_contract_gaps": ["evidence_ids"],
        "approve_blocked": True,
        "display": {"title": "Revenue"},
        "authority_view": {},
        "allowed_actions": ["edit", "reject"],
        "evidence_claims": [{"secret": True}],
        "validation": {"status": "ok"},
    })
    assert safe["proposed_fields"]["formula_sql"] == "SUM(purchases.total_amount)"
    assert safe["metric_contract_gaps"] == ["evidence_ids"]
    assert safe["approve_blocked"] is True
    assert "evidence_claims" not in safe
    assert "validation" not in safe


@pytest.mark.asyncio
async def test_value_sampler_replaces_when_some_columns_skipped():
    from knowledge_base.agents.agent_value_sampler import sample_and_store_values

    columns = [
        {
            "table": "orders",
            "column": "city",
            "datatype": "varchar",
            "is_primary": False,
            "is_foreign": False,
            "is_identifier": False,
            "is_metric": False,
            "is_temporal": False,
        },
        {
            "table": "orders",
            "column": "notes",
            "datatype": "varchar",
            "is_primary": False,
            "is_foreign": False,
            "is_identifier": False,
            "is_metric": False,
            "is_temporal": False,
        },
    ]

    async def fake_sample(_db, table, column, max_cardinality):
        if column == "notes":
            return None  # non-fatal skip
        return ["A", "B"]

    with patch(
        "knowledge_base.agents.agent_value_sampler.sample_distinct_values",
        side_effect=fake_sample,
    ), patch(
        "knowledge_base.agents.agent_value_sampler.delete_kb_values_by_table",
        new=AsyncMock(return_value=1),
    ) as mock_delete, patch(
        "knowledge_base.agents.agent_value_sampler.store_kb_values",
        new=AsyncMock(return_value={"total": 2, "stored": 2, "failed": 0, "errors": []}),
    ):
        result = await sample_and_store_values(
            langchain_db=None,
            columns=columns,
            company_code="co",
            connection_id="42",
            replace_tables=["orders"],
        )

    mock_delete.assert_awaited_once()
    assert result["partial"] is True
    assert "orders.notes" in (result.get("skipped_columns") or [])
