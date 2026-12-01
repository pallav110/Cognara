"""Grain enumeration, switching, join-graph, and re-explore tests."""

from __future__ import annotations

import inspect
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from simple_nlsql import graph as graph_module
from jev_nlsql.subgraph import _route_after_validator
from simple_nlsql.grain_conflict import detect_grain_conflict
from simple_nlsql.nodes.bridge_sql import bridge_sql_node
from simple_nlsql.nodes.explorer import _build_explorer_request, explorer_node
from simple_nlsql.nodes.reflector import (
    GrainReflection,
    build_grain_reflector_user_message,
    proceed_with_best_snapshot,
    reflector_node,
)
from simple_nlsql.nodes.sql_from_evidence import _excluded_measures, _retry_feedback, sql_from_evidence_node
from simple_nlsql.nodes.validator import validator_node_wrapper
from simple_nlsql.prompts import GRAIN_REFLECTOR_SYSTEM_PROMPT
from simple_nlsql.schema_explorer.candidate_grains import (
    CandidateGrain,
    _question_prefers_line_grain,
    enumerate_candidate_grains,
)
from simple_nlsql.schema_explorer.contracts import DanglingKeyFact, ExplorerResult, ExplorerStats, RelationshipCandidate
from simple_nlsql.schema_explorer.merge import new_merge_state, stem_matches_table
from simple_nlsql.schema_explorer.middleware.merge import apply_merge_after_tool
from simple_nlsql.schema_explorer.outcome import build_explorer_result
from simple_nlsql.schema_explorer.relationships import apply_validation_to_state
from simple_nlsql.schema_explorer.snapshot.store import write_snapshot_files
from simple_nlsql.schema_explorer.sql_from_evidence import build_sql_pack
from simple_nlsql.schema_explorer.tools import ExplorerToolContext, read_schema
from simple_nlsql.state import SimpleNLSQLState
from simple_nlsql.tests.conftest import (
    base_grain_state,
    col,
    grain,
    observed_table,
    result_5274,
    validated_edge,
)


def test_enumerate_grains_from_read_catalog():
    grains = enumerate_candidate_grains(
        result_5274(),
        structured_intent={"metric": "units sold", "dimensions": ["product"]},
        question="give me top 5 most sold products",
    )

    assert len(grains) >= 2
    keys = {(grain.fact_table, grain.metric_column) for grain in grains}
    assert ("oim_job_items", "quantity") in keys
    assert ("invoice_items", "qty_ordered") in keys
    assert ("sales_order_items", "qty") in keys
    assert grains[0].grain_id == "g0"
    assert grains[0].fact_table == "oim_job_items"
    assert grains[0].dimension_table == "products"
    assert grains[0].join_edges


def test_polymorphic_table_is_penalized_not_dropped():
    grains = enumerate_candidate_grains(
        result_5274(),
        question="give me top 5 most sold products",
    )

    by_table = {grain.fact_table: grain for grain in grains}
    assert "sales_order_items" in by_table
    assert by_table["sales_order_items"].score < by_table["oim_job_items"].score


def test_no_metric_columns_returns_fallback_grain():
    result = ExplorerResult(
        outcome="ready_for_sql",
        snapshot_id="empty-metrics",
        observed_catalog={
            "products": observed_table(
                "products",
                col("product_id", "int(11)"),
                col("name", "varchar(255)"),
            ),
        },
        stats=ExplorerStats(),
    )

    grains = enumerate_candidate_grains(result, question="list products")

    assert len(grains) == 1
    assert grains[0].fact_table == "products"
    assert grains[0].metric_column == ""
    assert "no metric column" in grains[0].notes


def test_deprecated_column_is_penalized():
    result = ExplorerResult(
        outcome="ready_for_sql",
        snapshot_id="deprecated",
        observed_catalog={
            "line_items": observed_table(
                "line_items",
                col("qty", comment="deprecated — use invoice_items"),
            ),
            "invoice_items": observed_table("invoice_items", col("qty_ordered")),
        },
        stats=ExplorerStats(),
    )

    grains = enumerate_candidate_grains(result, question="top sold products")
    scores = {(g.fact_table, g.metric_column): g.score for g in grains}
    assert scores[("invoice_items", "qty_ordered")] > scores[("line_items", "qty")]


def test_sql_pack_includes_hypothesis_menu():
    result = result_5274()
    grains = enumerate_candidate_grains(
        result,
        question="give me top 5 most sold products",
        structured_intent={"metric": "units sold", "dimensions": ["product"]},
    )

    pack = build_sql_pack(
        "give me top 5 most sold products",
        result,
        candidate_grains=grains,
        structured_intent={"metric": "units sold", "dimensions": ["product"]},
    )

    assert "## Measure hypotheses (from read catalog — pick ONE)" in pack
    assert "fact=oim_job_items.quantity" in pack
    assert "## Structured intent" in pack
    assert "## Active grain" not in pack
    assert "## Tables read (mini-DDL)" in pack
    assert "oim_job_items" in pack
    assert "products" in pack
    assert "sales_order_items" in pack


def test_ranking_revenue_question_does_not_imply_line_grain():
    assert _question_prefers_line_grain("top 10 highest revenue jobs", None) is False


@pytest.mark.asyncio
async def test_sql_from_evidence_node_passes_candidate_grains_on_first_call():
    result = result_5274()
    state = base_grain_state(schema_explorer_result=result.model_dump())

    with patch(
        "simple_nlsql.nodes.sql_from_evidence.generate_sql_from_evidence",
        new_callable=AsyncMock,
    ) as mock_generate:
        mock_generate.return_value = (None, [], "pack", None)
        with patch(
            "simple_nlsql.nodes.sql_from_evidence.adispatch_custom_event",
            new_callable=AsyncMock,
        ):
            await sql_from_evidence_node(state)

    grains = mock_generate.await_args.kwargs["candidate_grains"]
    assert grains
    assert grains[0]["fact_table"] == "oim_job_items"
    assert mock_generate.await_args.kwargs["locked_hypothesis"] is None
    assert mock_generate.await_args.kwargs["suggested_next_grain"] is None


@pytest.mark.asyncio
async def test_sql_from_evidence_node_passes_suggested_next_on_alt_retry():
    result = result_5274()
    state = base_grain_state(
        schema_explorer_result=result.model_dump(),
        reflection_strategy="retry_alt_grain",
        active_grain_index=1,
    )

    with patch(
        "simple_nlsql.nodes.sql_from_evidence.generate_sql_from_evidence",
        new_callable=AsyncMock,
    ) as mock_generate:
        mock_generate.return_value = (None, [], "pack", None)
        with patch(
            "simple_nlsql.nodes.sql_from_evidence.adispatch_custom_event",
            new_callable=AsyncMock,
        ):
            await sql_from_evidence_node(state)

    suggested = mock_generate.await_args.kwargs["suggested_next_grain"]
    assert suggested is not None
    assert suggested.fact_table == "invoice_items"
    assert mock_generate.await_args.kwargs["locked_hypothesis"] is None


@pytest.mark.asyncio
async def test_sql_from_evidence_node_locks_hypothesis_on_same_grain_retry():
    result = result_5274()
    state = base_grain_state(
        schema_explorer_result=result.model_dump(),
        reflection_strategy="retry_same_grain",
        sql_hypothesis={
            "grain_id": "g0",
            "fact_table": "oim_job_items",
            "metric_column": "quantity",
            "join_strategy": "join via products",
        },
        reflection_feedback=["loosen the date filter"],
    )

    with patch(
        "simple_nlsql.nodes.sql_from_evidence.generate_sql_from_evidence",
        new_callable=AsyncMock,
    ) as mock_generate:
        mock_generate.return_value = (None, [], "pack", state["sql_hypothesis"])
        with patch(
            "simple_nlsql.nodes.sql_from_evidence.adispatch_custom_event",
            new_callable=AsyncMock,
        ):
            updates = await sql_from_evidence_node(state)

    locked = mock_generate.await_args.kwargs["locked_hypothesis"]
    assert locked["fact_table"] == "oim_job_items"
    assert locked["metric_column"] == "quantity"
    assert updates.get("sql_hypothesis") == state["sql_hypothesis"]


def test_excluded_measure_on_alt_retry():
    state = base_grain_state(
        tried_grains=[
            {
                "grain_id": "g0",
                "fact_table": "oim_job_items",
                "metric_column": "quantity",
                "rows_count": 5,
                "reason": "all zero",
            }
        ],
        reflection_strategy="retry_alt_grain",
        active_grain_index=1,
    )

    excluded = _excluded_measures(state)
    assert ("oim_job_items", "quantity") in excluded

    pack = build_sql_pack(
        state["query"],
        result_5274(),
        excluded_measures=excluded,
        tried_grains=state["tried_grains"],
        suggested_next_grain=grain("g1", "invoice_items", "qty_ordered"),
    )
    assert "oim_job_items.quantity" in pack
    assert "## Already tried" in pack

    hints = _retry_feedback(state)
    assert not hints


def test_reflector_user_message_lists_unused_grains():
    message = build_grain_reflector_user_message(base_grain_state())

    assert "invoice_items" in message
    assert "qty_ordered" in message
    assert "sales_order_items" in message
    assert "Unused grains:" in message
    assert "retry_alt_grain" in GRAIN_REFLECTOR_SYSTEM_PROMPT
    assert "retry_same_grain" in GRAIN_REFLECTOR_SYSTEM_PROMPT


@pytest.mark.asyncio
async def test_reflector_retry_alt_bumpsgrain():
    state = base_grain_state()

    mock_llm = MagicMock()
    mock_llm.with_structured_output.return_value.ainvoke = AsyncMock(
        return_value=GrainReflection(
            action="retry_alt_grain",
            reason="measure is all zero",
            next_grain_id="g1",
            result_plausible=False,
        )
    )

    with patch(
        "simple_nlsql.nodes.reflector.get_llm_reasoning",
        return_value=mock_llm,
    ), patch(
        "simple_nlsql.nodes.reflector.adispatch_custom_event",
        new_callable=AsyncMock,
    ):
        updates = await reflector_node(state)

    assert updates["reflection_decision"] == "retry"
    assert updates["reflection_strategy"] == "retry_alt_grain"
    assert updates["active_grain_index"] == 1
    assert updates["reflection_feedback"] == []
    assert updates["tried_grains"][0]["grain_id"] == "g0"


@pytest.mark.asyncio
async def test_reflector_retry_same_keeps_index():
    state = base_grain_state()

    mock_llm = MagicMock()
    mock_llm.with_structured_output.return_value.ainvoke = AsyncMock(
        return_value=GrainReflection(
            action="retry_same_grain",
            reason="extra inner join removed rows",
            fix_hint="loosen the date filter",
            result_plausible=False,
        )
    )

    with patch(
        "simple_nlsql.nodes.reflector.get_llm_reasoning",
        return_value=mock_llm,
    ), patch(
        "simple_nlsql.nodes.reflector.adispatch_custom_event",
        new_callable=AsyncMock,
    ):
        updates = await reflector_node(state)

    assert updates["reflection_decision"] == "retry"
    assert updates["reflection_strategy"] == "retry_same_grain"
    assert "active_grain_index" not in updates
    assert updates["reflection_feedback"] == ["loosen the date filter"]


@pytest.mark.asyncio
async def test_reflector_proceed_on_plausible_nonzero():
    state = base_grain_state(
        query_result=[{"salesperson": "Alice", "total_sales": 120000.0}],
        rows_count=1,
    )

    mock_llm = MagicMock()
    mock_llm.with_structured_output.return_value.ainvoke = AsyncMock(
        return_value=GrainReflection(
            action="proceed",
            reason="non-zero ranking answers the question",
            result_plausible=True,
        )
    )

    with patch(
        "simple_nlsql.nodes.reflector.get_llm_reasoning",
        return_value=mock_llm,
    ), patch(
        "simple_nlsql.nodes.reflector.adispatch_custom_event",
        new_callable=AsyncMock,
    ):
        updates = await reflector_node(state)

    assert updates["reflection_decision"] == "proceed"


@pytest.mark.asyncio
async def test_reflector_alt_with_no_unused_grains_proceeds():
    state = base_grain_state(
        active_grain_index=2,
        tried_grains=[
            {"grain_id": "g0", "fact_table": "oim_job_items", "metric_column": "quantity"},
            {"grain_id": "g1", "fact_table": "invoice_items", "metric_column": "qty_ordered"},
        ],
    )

    mock_llm = MagicMock()
    mock_llm.with_structured_output.return_value.ainvoke = AsyncMock(
        return_value=GrainReflection(
            action="retry_alt_grain",
            reason="still wrong",
            next_grain_id="g3",
            result_plausible=False,
        )
    )

    with patch(
        "simple_nlsql.nodes.reflector.get_llm_reasoning",
        return_value=mock_llm,
    ), patch(
        "simple_nlsql.nodes.reflector.adispatch_custom_event",
        new_callable=AsyncMock,
    ):
        updates = await reflector_node(state)

    assert updates["reflection_decision"] == "proceed"


@pytest.mark.asyncio
async def test_reflector_keeps_best_result():
    state = base_grain_state(
        reflection_count=2,
        rows_count=0,
        query_result=[],
        best_result_snapshot={
            "sql": "SELECT ... FROM invoice_items",
            "query_result": [{"name": "Widget", "units_sold": 0}] * 5,
            "rows_count": 5,
            "grain_id": "g1",
            "metric_column": "qty_ordered",
        },
    )

    with patch(
        "simple_nlsql.nodes.reflector.adispatch_custom_event",
        new_callable=AsyncMock,
    ):
        updates = await reflector_node(state)

    assert updates["reflection_decision"] == "proceed"
    assert updates["rows_count"] == 5
    assert "invoice_items" in updates["generated_sql"]


@pytest.mark.asyncio
async def test_reflector_budget_exhausted_returns_best_snapshot_rows():
    state = base_grain_state(
        reflection_count=2,
        rows_count=0,
        query_result=[],
        generated_sql="SELECT 'Cannot rank...' AS error_message",
        best_result_snapshot={
            "sql": (
                "SELECT g.group_name, SUM(i.total) AS total_sales_revenue "
                "FROM groups g JOIN invoices i ON i.job_fk = g.group_id"
            ),
            "query_result": [
                {"client_organization": "LKQ", "total_sales_revenue": 1086102},
                {"client_organization": "Philips", "total_sales_revenue": 974794},
            ],
            "rows_count": 10,
            "grain_id": "g0",
            "metric_column": "total",
        },
    )

    with patch(
        "simple_nlsql.nodes.reflector.adispatch_custom_event",
        new_callable=AsyncMock,
    ):
        updates = await reflector_node(state)

    assert updates["reflection_decision"] == "proceed"
    assert updates["rows_count"] == 10
    assert "LKQ" in str(updates["query_result"][0])
    assert "groups" in updates["generated_sql"]


def test_restore_best_snapshot_node_applies_best_rows():
    state = base_grain_state(
        rows_count=0,
        query_result=[],
        generated_sql="SELECT 'Cannot rank...' AS error_message",
        best_result_snapshot={
            "sql": "SELECT group_name, SUM(total) FROM groups",
            "query_result": [{"group_name": "LKQ", "total": 1086102}],
            "rows_count": 1,
            "grain_id": "g0",
            "metric_column": "total",
        },
    )

    updates = proceed_with_best_snapshot(state)

    assert updates["reflection_decision"] == "proceed"
    assert updates["rows_count"] == 1
    assert updates["query_result"][0]["group_name"] == "LKQ"


def test_proceed_with_best_snapshot_clears_stale_validation_errors():
    state = base_grain_state(
        validation_passed=False,
        validation_errors=["Query references unknown column(s): date_add"],
        rows_count=0,
        query_result=[],
        generated_sql="SELECT 'failed' AS error_message",
        best_result_snapshot={
            "sql": "SELECT group_name, SUM(total) FROM groups",
            "query_result": [{"group_name": "LKQ", "total": 1086102}],
            "rows_count": 1,
            "grain_id": "g1",
            "metric_column": "total",
        },
    )

    updates = proceed_with_best_snapshot(state)

    assert updates["validation_passed"] is True
    assert updates["validation_errors"] == []
    assert updates["rows_count"] == 1


def test_route_after_validator_goes_to_explainer_on_failure():
    state = base_grain_state(
        validation_passed=False,
        sql_retry_count=3,
        validation_errors=["unknown table"],
    )

    assert _route_after_validator(state) == "explainer"


def test_graph_uses_jev_fallback_subgraph():
    source = inspect.getsource(graph_module)
    assert "explorer_pipeline" in source
    assert "get_fallback_subgraph" in source

    from jev_nlsql.subgraph import build_fallback_subgraph as jev_build_fallback_subgraph

    subgraph_source = inspect.getsource(jev_build_fallback_subgraph)
    assert '"phase4_sql"' in subgraph_source
    assert '"load_snapshot"' in subgraph_source
    assert '"explainer"' in subgraph_source
    assert '"reflector"' not in subgraph_source


@pytest.mark.asyncio
async def test_validator_retry_does_not_bumpgrain():
    sql = "SELECT quantity FROM oim_job_items"
    state: SimpleNLSQLState = {
        "query": "top products",
        "connection_id": "1",
        "generated_sql": sql,
        "available_tables": ["oim_job_items", "products"],
        "grounded_tables": ["oim_job_items"],
        "column_context": {"oim_job_items": ["quantity"]},
        "join_conditions": [],
        "join_proofs": {},
        "assembled_context": "",
        "schema_commitments": [],
        "skip_join_guardrail": True,
        "structured_intent": {"complexity": "simple"},
        "sql_retry_count": 0,
        "active_grain_index": 1,
        "candidate_grains": [
            grain("g0", "oim_job_items", "quantity").model_dump(),
            grain("g1", "invoice_items", "qty_ordered").model_dump(),
        ],
    }

    mock_db = MagicMock()
    mock_db.dialect = "mysql"

    with patch("nlsql.post_graph.validator.get_langchain_db", return_value=mock_db):
        with patch(
            "nlsql.post_graph.validator.adispatch_custom_event",
            new_callable=AsyncMock,
        ):
            result = await validator_node_wrapper(state)

    assert "active_grain_index" not in result


def test_grain_reflector_prompt_forbids_lifecycle_guess():
    lowered = GRAIN_REFLECTOR_SYSTEM_PROMPT.lower()
    assert "status values not named in the question" in lowered
    assert "lifecycle" in lowered or "status filters" in lowered
    assert "invoices not joined" not in lowered
    assert "aggregate-then-join" in lowered
    assert "execution timeout" in lowered


def test_execution_retry_feedback_adds_grain_safe_hint_on_timeout():
    from simple_nlsql.nodes.reflector import (
        _execution_retry_feedback,
        _is_query_timeout_error,
    )

    assert _is_query_timeout_error(
        None,
        "(pymysql.err.OperationalError) (3024, 'Query execution was interrupted')",
    )
    feedback = _execution_retry_feedback(
        "Query timed out after 30 seconds",
        "(pymysql.err.OperationalError) (3024, 'maximum statement execution time exceeded')",
    )
    assert len(feedback) == 2
    assert "aggregate-then-join" in feedback[1].lower()
    assert "distinct" in feedback[1].lower()

    non_timeout = _execution_retry_feedback("Syntax error near FROM", "1064 syntax error")
    assert len(non_timeout) == 1


def test_grain_reflector_prompt_has_no_parent_header_bias():
    lowered = GRAIN_REFLECTOR_SYSTEM_PROMPT.lower()
    assert "toward the parent" not in lowered
    assert "company-wide total while a read parent header" not in lowered
    assert "invoice totals" not in lowered


def test_reflector_user_message_includes_structural_grain_facts():
    result = ExplorerResult(
        outcome="ready_for_sql",
        snapshot_id="generic-clinic",
        observed_catalog={
            "charges": observed_table(
                "charges",
                col("amount"),
                col("encounter_fk", "int(11)"),
            ),
            "encounters": observed_table("encounters", col("total")),
        },
        dangling_keys=[
            DanglingKeyFact(
                table="charges",
                column="encounter_fk",
                stem="encounter",
                data_type="int(11)",
                evidence_id="ev-encounter-fk",
            )
        ],
    )
    state = base_grain_state(
        query="total revenue",
        schema_explorer_result=result.model_dump(),
    )
    message = build_grain_reflector_user_message(state)

    assert "Structural grain facts" in message
    assert "charges.encounter_fk" in message
    assert "matches read table encounters" in message
    assert "prefer parent" not in message.lower()
    assert "unnamed child" not in message


def test_stem_job_item_matches_oim_job_items():
    assert stem_matches_table("job_item", "oim_job_items") is True
    assert stem_matches_table("job_item", "order_items") is False


def test_invoice_items_job_item_fk_edge_seeded(tmp_path: Path):
    ddl = """
CREATE TABLE `oim_job_items` (
  `job_item_id` int(11) NOT NULL AUTO_INCREMENT,
  `quantity` decimal(15,2) DEFAULT NULL,
  `product_fk` int(11) DEFAULT NULL,
  PRIMARY KEY (`job_item_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE `invoice_items` (
  `invoice_item_id` int(11) NOT NULL AUTO_INCREMENT,
  `qty_ordered` decimal(15,2) DEFAULT NULL,
  `job_item_fk` int(11) DEFAULT NULL,
  PRIMARY KEY (`invoice_item_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
"""
    snapshot = write_snapshot_files(
        tmp_path / "phase_c",
        ddl,
        connection_id=242,
        company_code="AUG12MAVEN",
        database="testdb",
    )
    context = ExplorerToolContext.from_snapshot(
        snapshot,
        ["oim_job_items", "invoice_items"],
    )
    state = new_merge_state(snapshot.meta.snapshot_id)
    apply_merge_after_tool(
        state,
        "read_schema",
        read_schema("oim_job_items", context),
        table_index=context.table_index,
        effective_tables=context.effective_tables,
    )
    apply_merge_after_tool(
        state,
        "read_schema",
        read_schema("invoice_items", context),
        table_index=context.table_index,
        effective_tables=context.effective_tables,
    )
    notebook = apply_validation_to_state(
        state,
        effective_tables=context.effective_tables,
        table_index=context.table_index,
    )

    edge_keys = {
        (
            edge.left_table,
            edge.left_column,
            edge.right_table,
            edge.right_column,
        )
        for edge in notebook.relationships
        if edge.status != "rejected"
    }
    assert (
        "invoice_items",
        "job_item_fk",
        "oim_job_items",
        "job_item_id",
    ) in edge_keys


def test_pack_keeps_unused_fact_when_grain_pinned():
    result = result_5274()
    result = result.model_copy(
        update={
            "relationships": result.relationships
            + [
                RelationshipCandidate(
                    left_table="invoice_items",
                    left_column="job_item_fk",
                    right_table="oim_job_items",
                    right_column="job_item_id",
                    authority="suffix_pk_type",
                    confidence="medium",
                    status="validated",
                    reasons=["test"],
                ),
            ]
        }
    )
    grains = enumerate_candidate_grains(
        result,
        question="give me top 5 most sold products",
        structured_intent={"metric": "units sold", "dimensions": ["product"]},
    )
    invoice_grain = next(
        grain for grain in grains if grain.fact_table == "invoice_items"
    )
    assert invoice_grain.join_edges

    pack = build_sql_pack(
        "give me top 5 most sold products",
        result,
        candidate_grains=grains,
    )

    assert "invoice_items" in pack
    assert "oim_job_items" in pack
    assert "products" in pack
    assert "sales_order_items" in pack
    assert "### sales_order_items" in pack


def test_5274_has_multiple_join_backed_grains():
    result = result_5274()
    result = result.model_copy(
        update={
            "relationships": result.relationships
            + [
                RelationshipCandidate(
                    left_table="invoice_items",
                    left_column="job_item_fk",
                    right_table="oim_job_items",
                    right_column="job_item_id",
                    authority="suffix_pk_type",
                    confidence="medium",
                    status="validated",
                    reasons=["test"],
                ),
            ]
        }
    )
    grains = enumerate_candidate_grains(
        result,
        question="give me top 5 most sold products",
        structured_intent={"metric": "units sold", "dimensions": ["product"]},
    )
    join_backed = [grain for grain in grains if grain.join_edges]
    assert len(join_backed) >= 2
    assert {grain.fact_table for grain in join_backed} >= {
        "oim_job_items",
        "invoice_items",
    }

def test_reexplore_reads_one_unread_table():
    state: SimpleNLSQLState = {
        "query": "top sold products",
        "snapshot_id": "snap-1",
        "connection_id": "242",
        "company_code": "AUG12MAVEN",
        "effective_tables": ["products", "oim_job_items"],
        "explorer_required_reads": ["oim_jobs"],
        "structured_intent": {"metric": "units sold"},
    }

    request = _build_explorer_request(state)

    assert request.required_reads == ["oim_jobs"]


@pytest.mark.asyncio
async def test_reflector_re_explore_sets_required_read():
    result = result_5274().model_copy(update={"unread_candidates": ["oim_jobs"]})
    state = base_grain_state(
        schema_explorer_result=result.model_dump(),
        candidate_grains=[
            grain("g0", "oim_job_items", "quantity").model_dump(),
        ],
        tried_grains=[
            {
                "grain_id": "g0",
                "fact_table": "oim_job_items",
                "metric_column": "quantity",
                "rows_count": 0,
                "reason": "dead measure",
            }
        ],
        active_grain_index=0,
    )

    mock_llm = MagicMock()
    mock_llm.with_structured_output.return_value.ainvoke = AsyncMock(
        return_value=GrainReflection(
            action="re_explore",
            reason="all read grains are dead and oim_jobs is unread",
            result_plausible=False,
        )
    )

    with patch(
        "simple_nlsql.nodes.reflector.get_llm_reasoning",
        return_value=mock_llm,
    ), patch(
        "simple_nlsql.nodes.reflector.adispatch_custom_event",
        new_callable=AsyncMock,
    ):
        updates = await reflector_node(state)

    assert updates["reflection_strategy"] == "re_explore"
    assert updates["explorer_required_reads"] == ["oim_jobs"]


@pytest.mark.asyncio
async def test_explorer_node_uses_required_reads_path():
    existing = result_5274()
    state: SimpleNLSQLState = {
        "query": "top sold products",
        "snapshot_id": existing.snapshot_id,
        "connection_id": "242",
        "company_code": "AUG12MAVEN",
        "effective_tables": list(existing.observed_catalog.keys()),
        "schema_explorer_result": existing.model_dump(),
        "explorer_required_reads": ["oim_jobs"],
        "sql_dialect": "mysql",
    }

    merged = existing.model_copy(
        update={
            "observed_catalog": {
                **existing.observed_catalog,
            }
        }
    )

    with patch(
        "simple_nlsql.nodes.explorer.run_required_reads",
        new_callable=AsyncMock,
        return_value=merged,
    ) as mock_reads, patch(
        "simple_nlsql.nodes.explorer.run_explorer",
        new_callable=AsyncMock,
    ) as mock_explorer, patch(
        "simple_nlsql.nodes.explorer.adispatch_custom_event",
        new_callable=AsyncMock,
    ):
        updates = await explorer_node(state)

    mock_reads.assert_awaited_once()
    mock_explorer.assert_not_called()
    assert updates["grain_reexplore"] is True
    assert updates["explorer_required_reads"] == []


def test_clarify_only_on_conflicting_nonzero_grains():
    conflict_state = base_grain_state(
        tried_grains=[
            {
                "grain_id": "g0",
                "fact_table": "oim_job_items",
                "metric_column": "quantity",
                "query_result": [{"name": "Widget", "quantity": 120}],
                "score": 85,
            },
            {
                "grain_id": "g1",
                "fact_table": "invoice_items",
                "metric_column": "qty_ordered",
                "query_result": [{"name": "Gadget", "qty_ordered": 500}],
                "score": 70,
            },
        ],
        best_result_snapshot={
            "grain_id": "g1",
            "metric_column": "qty_ordered",
            "query_result": [{"name": "Gadget", "qty_ordered": 500}],
            "rows_count": 1,
        },
    )

    no_conflict_state = base_grain_state(
        tried_grains=[
            {
                "grain_id": "g0",
                "fact_table": "oim_job_items",
                "metric_column": "quantity",
                "query_result": [],
                "rows_count": 0,
                "score": 85,
            },
            {
                "grain_id": "g1",
                "fact_table": "invoice_items",
                "metric_column": "qty_ordered",
                "query_result": [{"name": "Gadget", "qty_ordered": 500}],
                "score": 70,
            },
        ],
        best_result_snapshot={
            "grain_id": "g1",
            "metric_column": "qty_ordered",
            "query_result": [{"name": "Gadget", "qty_ordered": 500}],
            "rows_count": 1,
        },
    )

    assert detect_grain_conflict(conflict_state) is not None
    assert detect_grain_conflict(no_conflict_state) is None


def test_explorer_prose_question_does_not_interrupt():
    result = result_5274().model_copy(
        update={
            "notebook_text": "Does sold mean shipped or invoiced?",
            "outcome": "ready_for_sql",
        }
    )
    state = base_grain_state(
        schema_explorer_result=result.model_dump(),
        tried_grains=[
            {
                "grain_id": "g0",
                "fact_table": "oim_job_items",
                "metric_column": "quantity",
                "query_result": [{"name": "Widget", "quantity": 0}],
                "rows_count": 5,
            }
        ],
    )

    assert result.outcome == "ready_for_sql"
    assert "?" in result.notebook_text
    assert detect_grain_conflict(state) is None


@pytest.mark.asyncio
async def test_bridge_reexplore_preserves_tried_grains():
    result = result_5274()
    tried = [
        {
            "grain_id": "g0",
            "fact_table": "oim_job_items",
            "metric_column": "quantity",
            "rows_count": 0,
            "reason": "dead",
        }
    ]
    state: SimpleNLSQLState = {
        "query": "top sold products",
        "schema_explorer_result": result.model_dump(),
        "effective_tables": list(result.observed_catalog.keys()),
        "grain_reexplore": True,
        "tried_grains": tried,
        "best_result_snapshot": {"rows_count": 0},
        "active_grain_index": 0,
    }

    with patch(
        "simple_nlsql.nodes.bridge_sql.adispatch_custom_event",
        new_callable=AsyncMock,
    ):
        updates = await bridge_sql_node(state)

    assert updates.get("tried_grains") == tried
    assert updates.get("grain_reexplore") is False
    assert updates.get("candidate_grains")
    first_grain = updates["candidate_grains"][0]
    assert first_grain["fact_table"] != "oim_job_items" or first_grain["metric_column"] != "quantity"


def test_route_after_validator_ends_when_sql_only():
    state = base_grain_state(validation_passed=True, sql_only=True)
    assert _route_after_validator(state) == "end"


@pytest.mark.asyncio
async def test_reflector_validator_exhaustion_switches_grain_without_llm():
    state = base_grain_state(
        validation_passed=False,
        sql_retry_count=3,
        validation_errors=[
            "The query uses oim_job_items instead of sales_order_items for units sold.",
        ],
        rows_count=0,
    )

    with patch(
        "simple_nlsql.nodes.reflector.adispatch_custom_event",
        new_callable=AsyncMock,
    ):
        updates = await reflector_node(state)

    assert updates["reflection_decision"] == "retry"
    assert updates["reflection_strategy"] == "retry_alt_grain"
    assert updates["active_grain_index"] == 1
    assert updates["sql_retry_count"] == 0
    assert updates["tried_grains"][0]["grain_id"] == "g0"
