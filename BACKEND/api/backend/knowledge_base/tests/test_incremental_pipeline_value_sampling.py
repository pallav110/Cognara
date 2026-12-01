"""Tests for _prepare_value_sampling_columns_node — builds the agent2-shaped
state["columns"] the value sampler needs, scoped to only the tables a ddl_update
actually touched (ddl_update skips agent1/agent2, so this never got populated
before, and value_sampling silently never ran on incremental updates)."""
import pytest
from unittest.mock import AsyncMock, patch

from knowledge_base.orchestrator.incremental_pipeline import (
    _prepare_value_sampling_columns_node,
)
from knowledge_base.orchestrator.langgraph_pipeline import _value_sampling_node

pytestmark = pytest.mark.asyncio


def _parsed_table(name, columns):
    return {
        "table_name": name,
        "columns": [{"name": c, "type": "varchar"} for c in columns],
        "primary_key": [],
        "foreign_keys": [],
    }


class TestPrepareValueSamplingColumns:
    async def test_scopes_to_affected_tables_only(self):
        state = {
            "parsed_tables": [
                _parsed_table("orders", ["city", "status"]),
                _parsed_table("customers", ["region"]),
                _parsed_table("untouched_table", ["whatever"]),
            ],
            "affected_tables": ["orders", "customers"],
        }
        result = await _prepare_value_sampling_columns_node(state)

        tables_in_output = {c["table"] for c in result["columns"]}
        assert tables_in_output == {"orders", "customers"}
        columns_in_output = {c["column"] for c in result["columns"]}
        assert columns_in_output == {"city", "status", "region"}

    async def test_no_affected_tables_yields_empty_columns(self):
        state = {
            "parsed_tables": [_parsed_table("orders", ["city"])],
            "affected_tables": [],
        }
        result = await _prepare_value_sampling_columns_node(state)
        assert result["columns"] == []

    async def test_no_parsed_tables_yields_empty_columns(self):
        state = {"parsed_tables": [], "affected_tables": ["orders"]}
        result = await _prepare_value_sampling_columns_node(state)
        assert result["columns"] == []

    async def test_output_shape_matches_agent2_columns(self):
        state = {
            "parsed_tables": [_parsed_table("orders", ["city"])],
            "affected_tables": ["orders"],
        }
        result = await _prepare_value_sampling_columns_node(state)
        col = result["columns"][0]
        for key in ("table", "column", "datatype", "is_primary", "is_foreign", "is_identifier", "is_metric", "is_temporal"):
            assert key in col


async def test_governed_value_sampling_does_not_touch_unaffected_tables():
    state = {
        "company_code": "COMP",
        "connection_id": 7,
        "pipeline_mode": "ddl_update",
        "affected_tables": ["orders"],
        "columns": [
            {"table": "orders", "column": "status"},
            {"table": "customers", "column": "region"},
        ],
    }
    sampler = AsyncMock(return_value={"stored": 1})
    with patch("config.settings.ENABLE_VALUE_GROUNDING", True), patch(
        "nlsql.agent_core.tools.get_langchain_db", return_value=object()
    ), patch(
        "knowledge_base.agents.agent_value_sampler.sample_and_store_values",
        sampler,
    ):
        await _value_sampling_node(state)

    assert sampler.await_args.args[1] == [{"table": "orders", "column": "status"}]
    assert sampler.await_args.kwargs["replace_tables"] == ["orders"]
