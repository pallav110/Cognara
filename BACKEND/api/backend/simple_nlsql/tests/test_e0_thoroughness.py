"""E0 thoroughness: structural gaps, emit_grounded_evidence, obfuscated schema."""

from __future__ import annotations

from pathlib import Path

import pytest

from simple_nlsql.schema_explorer.contracts import GroundedSchemaEvidence
from simple_nlsql.schema_explorer.grounded_evidence import (
    store_grounded_evidence,
    validate_emit_grounded_evidence,
)
from simple_nlsql.schema_explorer.merge import merge_tool_result, new_merge_state
from simple_nlsql.schema_explorer.outcome import build_explorer_result
from simple_nlsql.schema_explorer.snapshot.store import write_snapshot_files
from simple_nlsql.schema_explorer.state import ExplorerState
from simple_nlsql.schema_explorer.structural_gaps import format_structural_gap_nudge
from simple_nlsql.schema_explorer.tools import ExplorerToolContext, read_schema, search_schema
from simple_nlsql.schema_explorer.turn_prompt import build_turn_system_prompt
from simple_nlsql.schema_explorer.unread_candidates import list_unread_candidates
from simple_nlsql.schema_explorer.contracts import ExplorerRequest, ExplorerStats

FIXTURES_DIR = Path(__file__).parent / "fixtures"
OBFUSCATED_ERP = FIXTURES_DIR / "obfuscated_erp.sql"


@pytest.fixture
def obfuscated_context(tmp_path: Path) -> ExplorerToolContext:
    snapshot = write_snapshot_files(
        tmp_path / "obf",
        OBFUSCATED_ERP.read_text(encoding="utf-8"),
        connection_id=99,
        company_code="test",
        database="testdb",
    )
    return ExplorerToolContext.from_snapshot(
        snapshot,
        ["hdr_401", "lin_402", "dim_cust_9"],
    )


def test_structural_gap_after_header_read_points_to_line_table(obfuscated_context: ExplorerToolContext):
    state = new_merge_state(obfuscated_context.snapshot.meta.snapshot_id)
    merge_tool_result(
        state,
        "search_schema",
        search_schema("val_amt", obfuscated_context),
        table_index=obfuscated_context.table_index,
    )
    merge_tool_result(
        state,
        "read_schema",
        read_schema("hdr_401", obfuscated_context),
        table_index=obfuscated_context.table_index,
    )
    notebook = state.to_notebook()
    unread = list_unread_candidates(
        merge_state=state,
        effective_tables=obfuscated_context.effective_tables,
        question="aggregate val_amt by doc",
        search_terms=["doc", "val"],
    )
    gaps = format_structural_gap_nudge(
        notebook,
        effective_tables=obfuscated_context.effective_tables,
        unread_candidates=unread,
        merge_state=state,
    )
    joined = " ".join(gaps).lower()
    assert "lin_402" in joined or "doc_n" in joined
    assert "revenue" not in joined
    assert "invoice" not in joined


def test_emit_grounded_evidence_validates_obfuscated_metric(obfuscated_context: ExplorerToolContext):
    state = new_merge_state(obfuscated_context.snapshot.meta.snapshot_id)
    merge_tool_result(
        state,
        "read_schema",
        read_schema("hdr_401", obfuscated_context),
        table_index=obfuscated_context.table_index,
    )
    merge_tool_result(
        state,
        "read_schema",
        read_schema("lin_402", obfuscated_context),
        table_index=obfuscated_context.table_index,
    )

    evidence, error = validate_emit_grounded_evidence(
        state,
        fact_table="lin_402",
        metric_column="val_amt",
        aggregation_function="SUM",
        join_path=["hdr_401.doc_n = lin_402.doc_n"],
        dimension_columns=["lin_402.c_id"],
        filters_observed=["val_amt decimal column on lin_402"],
        evidence_reasoning="hdr_401 is header grain; val_amt on lin_402 is line amount.",
    )
    assert error is None
    assert evidence is not None
    assert evidence.source == "explorer"
    assert evidence.metric_column == "val_amt"
    assert evidence.filters_observed == ["val_amt decimal column on lin_402"]

    store_grounded_evidence(state, evidence)
    request = ExplorerRequest(
        question="aggregate val_amt by doc",
        snapshot_id=obfuscated_context.snapshot.meta.snapshot_id,
        effective_tables=list(obfuscated_context.effective_tables),
        company_code="test",
        connection_id=99,
    )
    result = build_explorer_result(
        state=ExplorerState(messages=[]),
        merge_state=state,
        request=request,
        stats=ExplorerStats(),
        search_terms=["val", "doc"],
    )
    assert result.grounded_evidence is not None
    assert result.grounded_evidence.source == "explorer"
    assert result.grounded_evidence.fact_table == "lin_402"


def test_emit_rejects_unread_join_table(obfuscated_context: ExplorerToolContext):
    state = new_merge_state(obfuscated_context.snapshot.meta.snapshot_id)
    merge_tool_result(
        state,
        "read_schema",
        read_schema("lin_402", obfuscated_context),
        table_index=obfuscated_context.table_index,
    )
    evidence, error = validate_emit_grounded_evidence(
        state,
        fact_table="lin_402",
        metric_column="val_amt",
        aggregation_function="SUM",
        join_path=["hdr_401.doc_n = lin_402.doc_n"],
        evidence_reasoning="missing hdr read",
    )
    assert evidence is None
    assert error is not None
    assert "hdr_401" in error


def test_turn_prompt_uses_structural_gaps_not_english_metric_words(obfuscated_context: ExplorerToolContext):
    state = new_merge_state(obfuscated_context.snapshot.meta.snapshot_id)
    merge_tool_result(
        state,
        "read_schema",
        read_schema("hdr_401", obfuscated_context),
        table_index=obfuscated_context.table_index,
    )
    prompt = build_turn_system_prompt(
        phase="TRACE",
        merge_state=state,
        question="aggregate val_amt by doc",
        search_terms=["val", "doc"],
        search_patterns=[],
        pivot=False,
        structured_intent=None,
        effective_tables=obfuscated_context.effective_tables,
    )
    lowered = prompt.lower()
    assert "emit_grounded_evidence" in lowered
    assert "question measure words" not in lowered
    assert "metric synonym" not in lowered
    assert "satellite/budget" not in lowered


def test_trace_and_gap_reasoning(obfuscated_context: ExplorerToolContext):
    """Verify trace & gap cycle on obfuscated ERP:
    1. Search question tokens ('doc', 'val')
    2. Read anchor candidate hdr_401 -> audit reveals lack of measure
    3. State gap -> expand search on doc_n -> find and read lin_402
    4. Ground lin_402.val_amt as the metric with join to hdr_401
    """
    state = new_merge_state(obfuscated_context.snapshot.meta.snapshot_id)

    # Step 1: Search question tokens
    search_res = search_schema("doc", obfuscated_context)
    merge_tool_result(state, "search_schema", search_res, table_index=obfuscated_context.table_index)

    # Step 2: Read anchor candidate
    read_hdr = read_schema("hdr_401", obfuscated_context)
    merge_tool_result(state, "read_schema", read_hdr, table_index=obfuscated_context.table_index)

    # Audit: hdr_401 has doc_n, c_id, hdr_dt — no measure column
    hdr_table = state.observed_catalog["hdr_401"]
    assert "doc_n" in [c.name for c in hdr_table.columns]
    assert not any(c.name == "val_amt" for c in hdr_table.columns)

    # Step 3: Expand search on connecting key / gap token
    search_gap = search_schema("doc_n", obfuscated_context)
    merge_tool_result(state, "search_schema", search_gap, table_index=obfuscated_context.table_index)

    # Step 4: Read candidate line table
    read_lin = read_schema("lin_402", obfuscated_context)
    merge_tool_result(state, "read_schema", read_lin, table_index=obfuscated_context.table_index)

    lin_table = state.observed_catalog["lin_402"]
    val_col = next(c for c in lin_table.columns if c.name == "val_amt")
    assert "decimal" in val_col.data_type.lower()

    # Step 5: Ground evidence and emit
    evidence, error = validate_emit_grounded_evidence(
        state,
        fact_table="lin_402",
        metric_column="val_amt",
        aggregation_function="SUM",
        join_path=["hdr_401.doc_n = lin_402.doc_n"],
        dimension_columns=["lin_402.c_id"],
        filters_observed=["val_amt >= 0"],
        evidence_reasoning="Traced from hdr_401 via doc_n to lin_402 where val_amt is the line measure.",
    )
    assert error is None
    assert evidence is not None
    assert evidence.fact_table == "lin_402"
    assert evidence.metric_column == "val_amt"

    store_grounded_evidence(state, evidence)

    request = ExplorerRequest(
        question="aggregate val_amt by doc",
        snapshot_id=obfuscated_context.snapshot.meta.snapshot_id,
        effective_tables=list(obfuscated_context.effective_tables),
        company_code="test",
        connection_id=99,
    )
    result = build_explorer_result(
        state=ExplorerState(messages=[]),
        merge_state=state,
        request=request,
        stats=ExplorerStats(),
        search_terms=["val", "doc"],
    )
    assert result.outcome == "ready_for_sql"
    assert result.grounded_evidence is not None
    assert result.grounded_evidence.fact_table == "lin_402"
    assert result.grounded_evidence.metric_column == "val_amt"

