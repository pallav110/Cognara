"""Integration tests for the Jev fallback subgraph."""

from __future__ import annotations

import inspect
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from jev_nlsql.join_compiler import compile_join_graph
from jev_nlsql.tests.test_jev_client import _typesafe_error
from langchain_typesafe.client import TypeSafeInternalServerError

from jev_nlsql.subgraph import (
    SNAPSHOT_NOT_READY_MESSAGE,
    build_fallback_subgraph,
    get_fallback_subgraph,
    load_snapshot_node,
    phase2_tables_node,
    phase3_joins_node,
    phase4_sql_node,
)
from jev_nlsql.tests.catalog_fixtures import declared_fk_catalog
from jev_nlsql.types import JoinEdge
from nlsql.state import NLSQLState
from simple_nlsql.fallback_subgraph import build_fallback_subgraph as exported_build_fallback_subgraph


def test_fallback_subgraph_exports_jev_pipeline():
    assert exported_build_fallback_subgraph is build_fallback_subgraph


def test_subgraph_node_chain():
    source = inspect.getsource(build_fallback_subgraph)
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
        assert f'"{node}"' in source


def test_get_fallback_subgraph_caches_by_state_schema():
    from jev_nlsql.subgraph import _fallback_subgraphs

    _fallback_subgraphs.clear()
    a = get_fallback_subgraph(state_schema=NLSQLState)
    b = get_fallback_subgraph(state_schema=NLSQLState)
    assert a is b


@pytest.mark.asyncio
async def test_load_snapshot_fails_closed_when_not_ready():
    state = {
        "company_code": "ACME",
        "connection_id": "1",
        "effective_tables": ["employees"],
    }
    with patch(
        "jev_nlsql.subgraph._load_snapshot_from_db",
        new=AsyncMock(return_value=None),
    ), patch(
        "jev_nlsql.subgraph.adispatch_custom_event",
        new_callable=AsyncMock,
    ):
        updates = await load_snapshot_node(state, {})

    assert updates["schema_explorer_blocked"] is True
    assert updates["final_response"] == SNAPSHOT_NOT_READY_MESSAGE
    assert updates["catalog_source"] == "jev_unavailable"


@pytest.mark.asyncio
async def test_load_snapshot_uses_jev_schema_snapshot_not_legacy_metakb_pins():
    catalog = declared_fk_catalog()
    graph = compile_join_graph(catalog, enable_inclusion=False)
    loaded = MagicMock()
    loaded.catalog = catalog
    loaded.graph = graph
    loaded.compiler_version = "jev-compiler-1"
    loaded.catalog_fingerprint = "fp-jev"

    state = {
        "company_code": "ACME",
        "connection_id": "7",
        "effective_tables": ["employees"],
        "available_tables": ["employees"],
        "catalog_source": "metakb",
        "metakb_catalog_id": 42,
        "direct_fallback_reason": "kb_unpublished",
    }

    with patch(
        "jev_nlsql.subgraph._load_snapshot_from_db",
        new=AsyncMock(return_value=loaded),
    ) as mock_jev_load, patch(
        "jev_nlsql.subgraph.adispatch_custom_event",
        new_callable=AsyncMock,
    ):
        updates = await load_snapshot_node(state, {"configurable": {"catalog_snapshot": object()}})

    mock_jev_load.assert_called_once()
    assert updates["catalog_source"] == "jev_snapshot"
    assert "employees" in updates["jev_pipeline_ctx"]["catalog"].tables


@pytest.mark.asyncio
async def test_phase2_tables_reads_catalog_from_jev_pipeline_ctx():
    catalog = declared_fk_catalog()
    graph = compile_join_graph(catalog, enable_inclusion=False)
    loaded = MagicMock()
    loaded.catalog = catalog
    loaded.graph = graph
    loaded.compiler_version = "jev-compiler-1"
    loaded.catalog_fingerprint = "fp-test"

    state = {
        "company_code": "ACME",
        "connection_id": "1",
        "effective_tables": ["employees"],
        "available_tables": ["employees"],
        "query": "count employees",
        "jev_expanded_sentence": "count employees",
    }

    with patch(
        "jev_nlsql.subgraph._load_snapshot_from_db",
        new=AsyncMock(return_value=loaded),
    ), patch(
        "jev_nlsql.subgraph.adispatch_custom_event",
        new_callable=AsyncMock,
    ), patch(
        "jev_nlsql.subgraph.phase2_score_tables",
        return_value=[("employees", 0.9)],
    ) as mock_score:
        loaded_updates = await load_snapshot_node(state, {})
        merged = {**state, **loaded_updates}
        merged["jev_pipeline_ctx"] = {
            **(merged.get("jev_pipeline_ctx") or {}),
            "expanded_sentence": "count employees",
        }
        phase2 = await phase2_tables_node(merged, {})

    mock_score.assert_called_once()
    assert phase2["grounded_tables"] == ["employees"]


@pytest.mark.asyncio
async def test_load_snapshot_applies_rbac_filter():
    catalog = declared_fk_catalog()
    graph = compile_join_graph(catalog, enable_inclusion=False)
    loaded = MagicMock()
    loaded.catalog = catalog
    loaded.graph = graph
    loaded.compiler_version = "jev-compiler-1"
    loaded.catalog_fingerprint = "fp-test"

    state = {
        "company_code": "ACME",
        "connection_id": "1",
        "effective_tables": ["employees"],
    }

    with patch(
        "jev_nlsql.subgraph._load_snapshot_from_db",
        new=AsyncMock(return_value=loaded),
    ), patch(
        "jev_nlsql.subgraph.filter_for_effective_tables",
        wraps=__import__("jev_nlsql.store", fromlist=["filter_for_effective_tables"]).filter_for_effective_tables,
    ) as mock_filter, patch(
        "jev_nlsql.subgraph.adispatch_custom_event",
        new_callable=AsyncMock,
    ):
        updates = await load_snapshot_node(state, {})

    mock_filter.assert_called_once()
    assert updates["catalog_source"] == "jev_snapshot"
    assert updates["available_tables"] == ["employees"]


@pytest.mark.asyncio
async def test_phase4_sql_maps_checker_failure_to_validation_errors():
    catalog = declared_fk_catalog()
    ctx = {
        "catalog": catalog,
        "expanded_sentence": "count employees",
        "grounded_tables": ["employees"],
        "bridge_tables": [],
        "selected_edges": [],
    }
    state = {
        "query": "how many employees",
        "jev_pipeline_ctx": ctx,
        "grounded_tables": ["employees"],
    }

    with patch(
        "jev_nlsql.subgraph.generate_sql_with_checker",
        return_value=("SELECT bad_col FROM employees", ["Unknown column: bad_col"]),
    ), patch(
        "jev_nlsql.subgraph.adispatch_custom_event",
        new_callable=AsyncMock,
    ):
        updates = await phase4_sql_node(state, {})

    assert "SELECT bad_col FROM employees" in updates["generated_sql"]
    assert updates["jev_pipeline_summary"]["syntax_valid"] is False


@pytest.mark.asyncio
async def test_phase2_tables_returns_friendly_error_when_jev_api_unavailable():
    catalog = declared_fk_catalog()
    graph = compile_join_graph(catalog, enable_inclusion=False)
    ctx = {"catalog": catalog, "graph": graph, "expanded_sentence": "count employees"}
    state = {"jev_pipeline_ctx": ctx, "jev_expanded_sentence": "count employees"}

    with patch(
        "jev_nlsql.subgraph.phase2_score_tables",
        side_effect=_typesafe_error(
            TypeSafeInternalServerError,
            "POST https://api.typesafe.ai/v1/systemone: 503 Service Unavailable",
        ),
    ), patch(
        "jev_nlsql.subgraph.adispatch_custom_event",
        new_callable=AsyncMock,
    ):
        updates = await phase2_tables_node(state, {})

    assert updates["schema_explorer_blocked"] is True
    assert "temporarily unavailable" in updates["final_response"].lower()
    assert updates["explorer_outcome"] == "jev_service_unavailable"


@pytest.mark.asyncio
async def test_phase3_joins_returns_friendly_error_when_jev_api_unavailable():
    catalog = declared_fk_catalog()
    graph = compile_join_graph(catalog, enable_inclusion=False)
    ctx = {
        "catalog": catalog,
        "graph": graph,
        "expanded_sentence": "count employees by department",
        "grounded_tables": ["employees", "departments"],
    }
    state = {
        "jev_pipeline_ctx": ctx,
        "jev_expanded_sentence": "count employees by department",
        "grounded_tables": ["employees", "departments"],
    }

    with patch(
        "jev_nlsql.subgraph.phase3_score_joins",
        side_effect=_typesafe_error(
            TypeSafeInternalServerError,
            "POST https://api.typesafe.ai/v1/systemone: 503 Service Unavailable",
        ),
    ), patch(
        "jev_nlsql.subgraph.adispatch_custom_event",
        new_callable=AsyncMock,
    ):
        updates = await phase3_joins_node(state, {})

    assert updates["schema_explorer_blocked"] is True
    assert "temporarily unavailable" in updates["final_response"].lower()


def test_route_after_validator_retries_sql_generation_before_explainer():
    from jev_nlsql.subgraph import _route_after_validator

    assert _route_after_validator({"validation_passed": False, "sql_retry_count": 1}) == "phase4_sql"
    assert _route_after_validator({"validation_passed": False, "sql_retry_count": 3}) == "explainer"
    assert (
        _route_after_validator(
            {
                "validation_passed": False,
                "sql_retry_count": 1,
                "join_guardrail_blocked": True,
            }
        )
        == "explainer"
    )
    assert (
        _route_after_validator(
            {
                "validation_passed": False,
                "sql_retry_count": 0,
                "early_sql": "SELECT 1",
            }
        )
        == "explainer"
    )
    assert _route_after_validator({"validation_passed": True}) == "executer"


@pytest.mark.asyncio
async def test_subgraph_routes_snapshot_miss_to_explainer():
    from langgraph.graph import END, START, StateGraph

    state = {
        "company_code": "ACME",
        "connection_id": "1",
        "effective_tables": ["employees"],
        "query": "count employees",
    }

    async def mock_explainer(state, config=None):
        return {"final_response": state.get("final_response", "blocked")}

    with patch(
        "jev_nlsql.subgraph._load_snapshot_from_db",
        new=AsyncMock(return_value=None),
    ), patch(
        "jev_nlsql.subgraph.adispatch_custom_event",
        new_callable=AsyncMock,
    ), patch(
        "jev_nlsql.subgraph.explainer_node_wrapper",
        mock_explainer,
    ):
        from jev_nlsql.subgraph import _fallback_subgraphs

        _fallback_subgraphs.clear()
        subgraph = build_fallback_subgraph(state_schema=NLSQLState)
        builder = StateGraph(NLSQLState)
        builder.add_node("simple_nlsql_fallback", subgraph)
        builder.add_edge(START, "simple_nlsql_fallback")
        builder.add_edge("simple_nlsql_fallback", END)
        graph = builder.compile()
        result = await graph.ainvoke(state, {})

    assert result.get("schema_explorer_blocked") is True
    assert result.get("final_response") == SNAPSHOT_NOT_READY_MESSAGE
