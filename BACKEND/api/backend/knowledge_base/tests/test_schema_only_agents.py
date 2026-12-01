"""Agents 4/5/6/7 run schema-only when SOP is empty (no early exit)."""
from __future__ import annotations

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from knowledge_base.agents.agent0_capability import _build_trigger_decisions
from knowledge_base.utils.schema_only import SCHEMA_ONLY_CHUNK


def test_triggers_always_true_without_sop():
    td = _build_trigger_decisions({}, has_sop=False)
    assert td["run_agent4_constraints"] is True
    assert td["run_agent5_metrics"] is True
    assert td["run_agent6_derived_logic"] is True
    assert td["run_agent7_business_rules"] is True
    assert td["run_agent10_kpis"] is True
    assert td["run_schema_metric_inference"] is True


def test_triggers_always_true_with_sop():
    td = _build_trigger_decisions(
        {
            "constraints": False,
            "metrics": False,
            "derived_logic": False,
            "business_rules": False,
            "kpis": False,
        },
        has_sop=True,
    )
    assert td["run_agent4_constraints"] is True
    assert td["run_agent5_metrics"] is True
    assert td["run_schema_metric_inference"] is False


@pytest.mark.asyncio
async def test_agent4_runs_schema_only_without_sop():
    from knowledge_base.agents.agent4_constraints import agent4_constraints

    mock_item = MagicMock()
    mock_item.model_dump.return_value = {
        "description": "payment_value should be non-negative",
        "table": "order_payments",
        "column": "payment_value",
        "operator": ">=",
        "values": ["0"],
        "sql_fragment": "order_payments.payment_value >= 0",
        "confidence": 0.6,
    }
    mock_out = MagicMock()
    mock_out.items = [mock_item]
    mock_llm = MagicMock()
    mock_llm.ainvoke = AsyncMock(return_value=mock_out)

    state = {
        "sop": "",
        "columns": [
            {"table": "order_payments", "column": "payment_value", "datatype": "decimal"},
        ],
        "claims": [],
        "capabilitymap": {"trigger_decisions": {"run_agent4_constraints": True}},
        "company_code": "T",
        "record_counts": {},
    }
    with patch("knowledge_base.utils.llm_provider.get_llm_lite") as get_lite:
        get_lite.return_value.with_structured_output = MagicMock(return_value=mock_llm)
        out = await agent4_constraints(state)
    assert "constraints" in out
    # Early-exit would leave ainvoke at 0; embedding follow-up may add more calls.
    assert mock_llm.ainvoke.await_count >= 1
    call_prompts = [
        str(c.args[0]) if c.args else str(c.kwargs)
        for c in mock_llm.ainvoke.await_args_list
    ]
    assert any("No SOP" in p or "schema columns" in p.lower() for p in call_prompts)


@pytest.mark.asyncio
async def test_agent6_runs_schema_only_without_sop():
    from knowledge_base.agents.agent6_derived_logic import agent6_derived_logic

    mock_item = MagicMock()
    mock_item.model_dump.return_value = {
        "logic_id": "is_high_value_payment",
        "description": "payment_value > 1000",
        "sql_case_when": "CASE WHEN order_payments.payment_value > 1000 THEN 1 ELSE 0 END",
        "affected_columns": ["order_payments.payment_value"],
        "output_column": "is_high_value",
        "confidence": 0.55,
    }
    mock_out = MagicMock()
    mock_out.items = [mock_item]
    mock_llm = MagicMock()
    mock_llm.ainvoke = AsyncMock(return_value=mock_out)

    state = {
        "sop": "",
        "columns": [
            {
                "table": "order_payments",
                "column": "payment_value",
                "column_id": "order_payments.payment_value",
                "datatype": "decimal",
            },
        ],
        "capabilitymap": {"trigger_decisions": {"run_agent6_derived_logic": True}},
        "company_code": "T",
        "record_counts": {},
    }
    with patch("knowledge_base.utils.llm_provider.get_llm_lite") as get_lite:
        get_lite.return_value.with_structured_output = MagicMock(return_value=mock_llm)
        out = await agent6_derived_logic(state)
    assert mock_llm.ainvoke.await_count >= 1
    assert "derivedlogic" in out
