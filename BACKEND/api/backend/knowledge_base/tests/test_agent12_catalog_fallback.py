import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from knowledge_base.agents.agent12_validation import (
    _validate_semantic_records_with_llm,
    agent12_validation,
)
from knowledge_base.models.agent_outputs import Agent12ValidationResult


@pytest.mark.asyncio
async def test_agent12_derives_known_tables_from_columns_when_table_records_are_missing():
    state = {
        "tables": [],
        "columns": [
            {"column_id": "orders.customer_id", "table": "orders", "column": "customer_id"},
            {"column_id": "customers.id", "table": "customers", "column": "id"},
        ],
        "relationships_all": [{
            "type": "join",
            "sourceagent": "agent3",
            "left_table": "orders",
            "left_column": "customer_id",
            "right_table": "customers",
            "right_column": "id",
            "origin": "ddl",
            "confidence": 0.95,
        }],
        "constraints": [],
        "metrics": [],
        "derivedlogic": [],
        "businessrules": [],
        "rolemappings": [],
        "flows": [],
        "kpis": [],
    }

    result = await agent12_validation(state)

    assert len(result["relationships_validated"]) == 1
    assert not [item for item in result["issueslog"] if item.get("type") == "join"]


@pytest.mark.asyncio
async def test_agent12_llm_validation_uses_function_calling_output():
    runnable = MagicMock()
    runnable.ainvoke = AsyncMock(return_value=Agent12ValidationResult(
        overall_status="PASS",
        issues=[],
        confidence="HIGH",
    ))
    llm = MagicMock()
    llm.with_structured_output.return_value = runnable

    with patch(
        "knowledge_base.agents.agent12_validation.get_llm_lite",
        return_value=llm,
    ):
        valid, _ = await _validate_semantic_records_with_llm(
            [{"type": "role_mapping", "structureddata": {"role": "admin"}}],
            "CREATE TABLE users (id INT)",
        )

    assert valid is True
    llm.with_structured_output.assert_called_once_with(
        Agent12ValidationResult,
        method="function_calling",
    )
