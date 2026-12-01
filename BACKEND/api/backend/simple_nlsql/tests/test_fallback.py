"""Consolidated tests for simple_nlsql fallback subgraph and explorer wiring."""

from __future__ import annotations

import inspect
from unittest.mock import AsyncMock, patch

import pytest

from simple_nlsql import fallback_subgraph as fb
from simple_nlsql.nodes.explorer import _build_explorer_request, _explorer_budgets
from simple_nlsql.nodes.sql_from_evidence import _explorer_question
from simple_nlsql.schema_explorer.contracts import (
    ClarificationAsk,
    ExplorerBudgets,
    ExplorerResult,
    ExplorerStats,
)
from simple_nlsql.schema_explorer.env_budgets import explorer_budgets_from_env
from simple_nlsql.state import SimpleNLSQLState
from nlsql.state import NLSQLState


# --- subgraph structure ---


def test_fallback_subgraph_node_chain():
    source = inspect.getsource(fb.build_fallback_subgraph)
    for node in (
        "load_snapshot",
        "phase1_expand",
        "phase2_tables",
        "phase3_joins",
        "phase4_sql",
        "validator",
        "executer",
        "synthesiser",
        "explainer",
    ):
        assert f'"{node}"' in source or f"'{node}'" in source


def test_fallback_subgraph_compiles_without_checkpointer():
    sg = fb.build_fallback_subgraph(state_schema=SimpleNLSQLState)
    assert sg is not None
    assert getattr(sg, "checkpointer", None) is None


def test_get_fallback_subgraph_caches_by_state_schema():
    from jev_nlsql.subgraph import _fallback_subgraphs

    _fallback_subgraphs.clear()
    a = fb.get_fallback_subgraph(state_schema=SimpleNLSQLState)
    b = fb.get_fallback_subgraph(state_schema=SimpleNLSQLState)
    c = fb.get_fallback_subgraph(state_schema=NLSQLState)
    assert a is b
    assert c is not a


# --- explorer question + budgets ---


def test_explorer_question_prefers_enriched_over_query():
    state = {
        "query": "top sales",
        "explorer_question": "top sales\nClarification: Which metric? → gross revenue",
    }
    assert _explorer_question(state) == state["explorer_question"]


def test_explorer_question_falls_back_to_query():
    state = {"query": "show orders", "explorer_question": ""}
    assert _explorer_question(state) == "show orders"


def test_build_explorer_request_uses_explorer_question():
    state = {
        "query": "top sales",
        "explorer_question": "top sales with gross revenue metric",
        "snapshot_id": "snap-1",
        "effective_tables": ["orders"],
        "connection_id": "1",
        "company_code": "ACME",
    }
    request = _build_explorer_request(state)
    assert request.question == "top sales with gross revenue metric"


def test_fallback_attempted_uses_env_budgets(monkeypatch):
    monkeypatch.setenv("NLSQL_SCHEMA_EXPLORER_MAX_MODEL_CALLS", "7")
    monkeypatch.setenv("NLSQL_SCHEMA_EXPLORER_MAX_SEARCH_CALLS", "11")
    monkeypatch.setenv("NLSQL_SCHEMA_EXPLORER_MAX_READ_CALLS", "9")
    monkeypatch.setenv("NLSQL_SCHEMA_EXPLORER_MAX_TABLES", "6")

    budgets = _explorer_budgets({"fallback_attempted": True})
    expected = explorer_budgets_from_env()

    assert budgets.max_model_calls == 7 == expected.max_model_calls
    assert budgets.max_search_calls == 11 == expected.max_search_calls
    assert budgets.max_read_calls == 9 == expected.max_read_calls
    assert budgets.max_observed_tables == 6 == expected.max_observed_tables


def test_standalone_path_uses_class_default_budgets():
    budgets = _explorer_budgets({"fallback_attempted": False})
    defaults = ExplorerBudgets()
    assert budgets.max_model_calls == defaults.max_model_calls
    assert budgets.max_search_calls == defaults.max_search_calls
    assert budgets.max_read_calls == defaults.max_read_calls
    assert budgets.max_observed_tables == defaults.max_observed_tables


def test_env_budgets_defaults_without_overrides(monkeypatch):
    for name in (
        "NLSQL_SCHEMA_EXPLORER_MAX_MODEL_CALLS",
        "NLSQL_SCHEMA_EXPLORER_MAX_SEARCH_CALLS",
        "NLSQL_SCHEMA_EXPLORER_MAX_READ_CALLS",
        "NLSQL_SCHEMA_EXPLORER_MAX_TABLES",
        "NLSQL_SCHEMA_EXPLORER_RECURSION_LIMIT",
    ):
        monkeypatch.delenv(name, raising=False)

    budgets = explorer_budgets_from_env()
    assert budgets.max_model_calls == 10
    assert budgets.max_search_calls == 20
    assert budgets.max_read_calls == 12
    assert budgets.max_observed_tables == 10
    assert budgets.recursion_limit == 40


# --- bridge_sql clarify + sql_from_evidence ---


@pytest.mark.asyncio
async def test_bridge_sql_clarify_appends_to_explorer_question():
    from simple_nlsql.nodes.bridge_sql import bridge_sql_node

    result = ExplorerResult(
        outcome="clarify",
        snapshot_id="snap-1",
        stats=ExplorerStats(),
        clarification=ClarificationAsk(question="Which date field should I use?"),
    )
    state = {
        "query": "top sales",
        "explorer_question": "top sales\nMetric: gross revenue",
        "schema_explorer_result": result.model_dump(),
        "effective_tables": ["orders"],
    }

    with patch(
        "simple_nlsql.nodes.bridge_sql.adispatch_custom_event",
        new_callable=AsyncMock,
    ), patch(
        "simple_nlsql.nodes.bridge_sql.interrupt",
        return_value="order_date",
    ):
        updates = await bridge_sql_node(state)

    assert "order_date" in updates["query"]
    assert "order_date" in updates["explorer_question"]
    assert "gross revenue" in updates["explorer_question"]
    assert updates["explorer_rerun"] is True


@pytest.mark.asyncio
async def test_bridge_sql_clarify_standalone_only_updates_query():
    from simple_nlsql.nodes.bridge_sql import bridge_sql_node

    result = ExplorerResult(
        outcome="clarify",
        snapshot_id="snap-1",
        stats=ExplorerStats(),
        clarification=ClarificationAsk(question="Which metric?"),
    )
    state = {
        "query": "top sales",
        "explorer_question": "",
        "schema_explorer_result": result.model_dump(),
        "effective_tables": ["orders"],
    }

    with patch(
        "simple_nlsql.nodes.bridge_sql.adispatch_custom_event",
        new_callable=AsyncMock,
    ), patch(
        "simple_nlsql.nodes.bridge_sql.interrupt",
        return_value="gross revenue",
    ):
        updates = await bridge_sql_node(state)

    assert "gross revenue" in updates["query"]
    assert "explorer_question" not in updates


@pytest.mark.asyncio
async def test_sql_from_evidence_uses_explorer_question_and_structured_intent():
    from simple_nlsql.nodes import sql_from_evidence as node_mod

    result = ExplorerResult(
        outcome="ready_for_sql",
        snapshot_id="snap-1",
        stats=ExplorerStats(),
    )
    state = {
        "query": "top sales",
        "explorer_question": "top sales — metric: gross revenue",
        "schema_explorer_result": result.model_dump(),
        "structured_intent": {"metric": "gross revenue", "dimensions": ["product"]},
        "sql_dialect": "mysql",
    }

    with patch.object(
        node_mod,
        "generate_sql_from_evidence",
        new_callable=AsyncMock,
        return_value=("SELECT 1", [], "pack", {"grain_id": "g0", "fact_table": "orders", "metric_column": "total"}),
    ) as mock_gen, patch.object(
        node_mod,
        "adispatch_custom_event",
        new_callable=AsyncMock,
    ):
        await node_mod.sql_from_evidence_node(state)

    mock_gen.assert_awaited_once()
    kwargs = mock_gen.await_args.kwargs
    assert mock_gen.await_args.args[0] == "top sales — metric: gross revenue"
    assert kwargs["structured_intent"] == {"metric": "gross revenue", "dimensions": ["product"]}
