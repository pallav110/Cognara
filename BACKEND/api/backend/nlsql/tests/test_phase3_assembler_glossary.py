"""Tests for supervisor/phase3_assembler.py — Phase 5B glossary definition threading."""
import pytest
from unittest.mock import AsyncMock, patch

from nlsql.supervisor.phase3_assembler import phase3_assembler_node

pytestmark = pytest.mark.asyncio


async def _run_assembler(state: dict):
    with patch(
        "nlsql.supervisor.phase3_assembler.adispatch_custom_event",
        new=AsyncMock(),
    ):
        return await phase3_assembler_node(state)


class TestGlossaryThreading:
    async def test_glossary_definitions_land_in_p1_feedback(self):
        state = {
            "glossary_hits": [
                {"term": "MRR", "definition": "Monthly recurring revenue", "schema_linked": False},
                {"term": "no-def", "schema_linked": False},  # missing definition — dropped
            ],
        }
        result = await _run_assembler(state)
        glossary = result["assembled_context"]["p1_feedback"]["glossary"]
        assert glossary == [{"term": "MRR", "definition": "Monthly recurring revenue"}]

    async def test_no_glossary_hits_yields_none(self):
        result = await _run_assembler({})
        assert result["assembled_context"]["p1_feedback"]["glossary"] is None

    async def test_glossary_in_priority_order(self):
        result = await _run_assembler({})
        assert "glossary" in result["assembled_context"]["priority_order"]

    async def test_runtime_metric_binding_is_authoritative_for_current_turn(self):
        result = await _run_assembler({
            "runtime_metric_binding": {
                "metric_name": "vendor_organization_count",
                "table": "purchase_orders",
                "column": "vendor_fk",
                "aggregation": "COUNT_DISTINCT",
                "formula": "COUNT(DISTINCT vendor_fk)",
                "null_handling": "IGNORE",
                "bound": True,
            },
        })

        metrics = result["assembled_context"]["p3_planner"]["metrics"]
        assert metrics[0]["metric_name"] == "vendor_organization_count"
        assert metrics[0]["aggregation"] == "COUNT_DISTINCT"
        assert metrics[0]["table"] == "purchase_orders"

    async def test_runtime_dimension_binding_is_exposed_to_sql_planning(self):
        binding = {
            "dimension_name": "vendor_type",
            "table": "purchase_orders",
            "column": "vendor_type",
            "bound": True,
        }

        result = await _run_assembler({"runtime_dimension_bindings": [binding]})

        assert result["assembled_context"]["p4_intent"]["dimension_bindings"] == [binding]
