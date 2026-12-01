"""Tests for Agent 10 — KPI Builder"""
import pytest
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

from knowledge_base.agents.agent10_kpis import (
    agent10_kpis,
    _apply_nullif_protection,
    _validate_dependencies,
    _normalize_kpi,
)

# Patch target: local import inside agent10 resolves from this module
_PATCH_TARGET = "knowledge_base.utils.llm_provider.get_llm_lite"


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

def _make_metric(name, col_id="orders.amount", agg="SUM", bound=True):
    return {
        "type": "metric",
        "source_agent": "agent5",
        "metric_name": name,
        "description": f"{name} description",
        "table": col_id.split(".")[0] if "." in col_id else "",
        "column": col_id.split(".")[1] if "." in col_id else "",
        "column_id": col_id if bound else None,
        "aggregation": agg,
        "formula": None,
        "null_handling": "COALESCE",
        "bound": bound,
        "unbound": not bound,
        "conflict_flag": False,
        "confidence": 0.85,
        "embedding_text": f"metric: {name}",
        "flagged_for_review": not bound,
    }


def _make_logic(logic_id, sql=None):
    return {
        "type": "derived_logic",
        "source_agent": "agent6",
        "logic_id": logic_id,
        "description": f"{logic_id} description",
        "sql_case_when": sql,
        "affected_columns": [],
        "output_column": None,
        "unresolved_references": [],
        "has_unresolved": False,
        "confidence": 0.75,
        "embedding_text": f"derived logic: {logic_id}",
        "flagged_for_review": False,
    }


def _make_columns():
    return [
        {"column_id": "orders.amount", "table": "orders", "column": "amount",
         "datatype": "decimal", "nullable": True},
        {"column_id": "orders.count", "table": "orders", "column": "count",
         "datatype": "int", "nullable": False},
    ]


def _make_state(metrics=None, derivedlogic=None, columns=None, trigger=True):
    return {
        "metrics": metrics if metrics is not None else [_make_metric("total_revenue")],
        "derivedlogic": derivedlogic if derivedlogic is not None else [],
        "columns": columns if columns is not None else _make_columns(),
        "capabilitymap": {"trigger_decisions": {"run_agent10_kpis": trigger}},
    }


def _mock_llm(content: str) -> MagicMock:
    resp = MagicMock()
    resp.content = content
    llm = MagicMock()
    llm.invoke.return_value = resp
    return llm


# ---------------------------------------------------------------------------
# Unit tests — pure deterministic helpers
# ---------------------------------------------------------------------------

class TestNullifProtection:
    def test_simple_division_wrapped(self):
        result = _apply_nullif_protection("total_revenue / total_orders")
        assert "NULLIF(total_orders, 0)" in result

    def test_already_protected_not_double_wrapped(self):
        formula = "total_revenue / NULLIF(total_orders, 0)"
        result = _apply_nullif_protection(formula)
        assert result.count("NULLIF") == 1

    def test_no_division_unchanged(self):
        formula = "SUM(orders.amount)"
        assert _apply_nullif_protection(formula) == formula

    def test_none_returns_none(self):
        assert _apply_nullif_protection(None) is None

    def test_empty_string_returns_empty(self):
        assert _apply_nullif_protection("") == ""

    def test_complex_formula_returned_unchanged(self):
        # Multi-operand expressions are not modified — ambiguous operator precedence
        formula = "a / b + c / d"
        assert _apply_nullif_protection(formula) == formula


class TestValidateDependencies:
    def test_known_metric_resolved(self):
        resolved, unresolved = _validate_dependencies(
            ["total_revenue"], {"total_revenue"}, set()
        )
        assert "total_revenue" in resolved
        assert unresolved == []

    def test_known_logic_resolved(self):
        resolved, unresolved = _validate_dependencies(
            ["high_value_flag"], set(), {"high_value_flag"}
        )
        assert "high_value_flag" in resolved
        assert unresolved == []

    def test_unknown_dep_unresolved(self):
        resolved, unresolved = _validate_dependencies(
            ["ghost_metric"], {"total_revenue"}, set()
        )
        assert resolved == []
        assert "ghost_metric" in unresolved

    def test_mixed_deps(self):
        resolved, unresolved = _validate_dependencies(
            ["total_revenue", "ghost_metric"],
            {"total_revenue"}, set()
        )
        assert len(resolved) == 1
        assert len(unresolved) == 1

    def test_case_insensitive_match(self):
        resolved, _ = _validate_dependencies(
            ["Total_Revenue"], {"total_revenue"}, set()
        )
        assert len(resolved) == 1


class TestNormalizeKpi:
    def _known(self):
        return {"total_revenue"}, {"high_value_flag"}, {"orders.amount", "orders.count"}

    def test_basic_normalization(self):
        known_m, known_l, col_ids = self._known()
        item = {
            "kpi_name": "avg_order_value",
            "description": "Average order value",
            "formula": "total_revenue / total_orders",
            "dependencies": ["total_revenue"],
            "unresolved_columns": [],
            "confidence": 0.80,
        }
        result = _normalize_kpi(item, known_m, known_l, col_ids, record_index=0)
        assert result["type"] == "kpi"
        assert result["sourceagent"] == "agent10"
        assert result["structureddata"]["kpi_name"] == "avg_order_value"
        assert "NULLIF" in result["structureddata"]["formula"]
        assert result["structureddata"]["dependencies"] == ["total_revenue"]
        assert result["confidence"] == 0.80

    def test_no_formula_flagged(self):
        known_m, known_l, col_ids = self._known()
        item = {"kpi_name": "mystery_kpi", "description": "?",
                "formula": None, "dependencies": [], "unresolved_columns": [], "confidence": 0.7}
        result = _normalize_kpi(item, known_m, known_l, col_ids, record_index=1)
        assert result.get("reviewrequired", False) is True
        assert result["structureddata"]["formula"] is None

    def test_unresolved_dep_flagged(self):
        known_m, known_l, col_ids = self._known()
        item = {"kpi_name": "bad_kpi", "description": "?",
                "formula": "x / y", "dependencies": ["ghost_dep"],
                "unresolved_columns": [], "confidence": 0.7}
        result = _normalize_kpi(item, known_m, known_l, col_ids, record_index=2)
        assert result.get("reviewrequired", False) is True
        assert "ghost_dep" in result["structureddata"]["unresolved_dependencies"]

    def test_formula_col_refs_checked(self):
        """Column refs in formula that aren't in schema go to unresolved_columns."""
        known_m, known_l, col_ids = self._known()
        item = {"kpi_name": "kpi_with_bad_col", "description": "?",
                "formula": "orders.amount / orders.nonexistent",
                "dependencies": [], "unresolved_columns": [], "confidence": 0.8}
        result = _normalize_kpi(item, known_m, known_l, col_ids, record_index=3)
        assert any("nonexistent" in u for u in result["structureddata"]["unresolved_columns"])

    def test_confidence_clamped(self):
        known_m, known_l, col_ids = self._known()
        item = {"kpi_name": "x", "description": "", "formula": "1",
                "dependencies": [], "unresolved_columns": [], "confidence": 99.0}
        result = _normalize_kpi(item, known_m, known_l, col_ids, record_index=4)
        assert result["confidence"] == 1.0


# ---------------------------------------------------------------------------
# Integration tests — agent10_kpis()
# ---------------------------------------------------------------------------

def _make_llm_mock(pydantic_return):
    runnable = MagicMock()
    runnable.ainvoke = AsyncMock(return_value=pydantic_return)
    llm = MagicMock()
    llm.with_structured_output = MagicMock(return_value=runnable)
    return llm


def _make_llm_error_mock(exc):
    runnable = MagicMock()
    runnable.ainvoke = AsyncMock(side_effect=exc)
    llm = MagicMock()
    llm.with_structured_output = MagicMock(return_value=runnable)
    return llm


def _kpi_item(kpi_name, description="", formula="1", deps=None, unresolved=None, confidence=0.8):
    from knowledge_base.models.agent_outputs import KPIItem
    return KPIItem(
        kpi_name=kpi_name,
        description=description,
        formula=formula,
        dependencies=deps or [],
        unresolved_columns=unresolved or [],
        confidence=confidence,
    )


def test_skipped_when_not_triggered():
    state = _make_state(trigger=False)
    result = asyncio.run(agent10_kpis(state))
    assert result["kpis"] == []


def test_skipped_when_no_metrics_or_logic():
    state = _make_state(metrics=[], derivedlogic=[])
    result = asyncio.run(agent10_kpis(state))
    assert result["kpis"] == []


def test_llm_failure_returns_empty():
    state = _make_state()
    llm = _make_llm_error_mock(RuntimeError("no key"))
    with patch(_PATCH_TARGET, return_value=llm):
        result = asyncio.run(agent10_kpis(state))
    assert result["kpis"] == []


def test_valid_kpi_normalized():
    from knowledge_base.models.agent_outputs import KPIsOutput
    state = _make_state(
        metrics=[_make_metric("total_revenue"), _make_metric("total_orders", col_id="orders.count")],
        derivedlogic=[_make_logic("high_value_flag")],
    )
    result_model = KPIsOutput(items=[_kpi_item(
        "avg_order_value", "Average revenue per order",
        "total_revenue / total_orders", deps=["total_revenue", "total_orders"], confidence=0.85,
    )])
    llm = _make_llm_mock(result_model)
    with patch(_PATCH_TARGET, return_value=llm):
        result = asyncio.run(agent10_kpis(state))

    kpis = result["kpis"]
    assert len(kpis) == 1
    k = kpis[0]
    assert k["type"] == "kpi"
    assert k["sourceagent"] == "agent10"
    assert k["structureddata"]["kpi_name"] == "avg_order_value"
    assert "NULLIF(total_orders, 0)" in k["structureddata"]["formula"]
    assert k["confidence"] == 0.85
    assert "total_revenue" in k["structureddata"]["dependencies"]
    assert "total_orders" in k["structureddata"]["dependencies"]
    assert k.get("reviewrequired", False) is False
    assert k["embeddingtext"] is not None
    assert k["metadata"] is not None


def test_kpi_with_unresolved_dep_flagged():
    from knowledge_base.models.agent_outputs import KPIsOutput
    state = _make_state(metrics=[_make_metric("total_revenue")])
    result_model = KPIsOutput(items=[_kpi_item(
        "mystery_rate", "Uses unknown metric",
        "total_revenue / ghost_metric", deps=["total_revenue", "ghost_metric"], confidence=0.70,
    )])
    llm = _make_llm_mock(result_model)
    with patch(_PATCH_TARGET, return_value=llm):
        result = asyncio.run(agent10_kpis(state))

    kpis = result["kpis"]
    assert len(kpis) == 1
    assert kpis[0].get("reviewrequired", False) is True
    assert "ghost_metric" in kpis[0]["structureddata"]["unresolved_dependencies"]


def test_kpi_runs_with_only_derivedlogic():
    """Agent 10 should run if only derivedlogic is present (no metrics)."""
    from knowledge_base.models.agent_outputs import KPIsOutput
    state = _make_state(
        metrics=[],
        derivedlogic=[_make_logic("high_value_flag", sql="CASE WHEN amount > 1000 THEN 1 ELSE 0 END")],
    )
    result_model = KPIsOutput(items=[_kpi_item(
        "high_value_rate", "Rate of high value orders",
        "SUM(high_value_flag) / COUNT(*)", deps=["high_value_flag"], confidence=0.75,
    )])
    llm = _make_llm_mock(result_model)
    with patch(_PATCH_TARGET, return_value=llm):
        result = asyncio.run(agent10_kpis(state))

    assert len(result["kpis"]) == 1
    assert result["kpis"][0]["structureddata"]["kpi_name"] == "high_value_rate"


def test_uses_structured_output_and_ainvoke():
    """Agent 10 must use the structured-output API (with_structured_output + ainvoke)."""
    from knowledge_base.models.agent_outputs import KPIsOutput
    llm = _make_llm_mock(KPIsOutput(items=[]))
    with patch(_PATCH_TARGET, return_value=llm):
        asyncio.run(agent10_kpis(_make_state()))
    llm.with_structured_output.assert_called_once()
    runnable = llm.with_structured_output.return_value
    runnable.ainvoke.assert_called()
