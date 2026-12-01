"""GroundedSchemaEvidence contract and bridge wiring."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from simple_nlsql.nodes.bridge_sql import bridge_sql_node
from simple_nlsql.schema_explorer.contracts import ExplorerRequest, ExplorerStats
from simple_nlsql.schema_explorer.grounded_evidence import (
    derive_grounded_evidence,
    format_join_path,
    infer_aggregation_function,
)
from simple_nlsql.schema_explorer.merge import new_merge_state
from simple_nlsql.schema_explorer.outcome import build_explorer_result
from simple_nlsql.schema_explorer.snapshot.store import write_snapshot_files
from simple_nlsql.schema_explorer.sql_from_evidence import build_sql_pack
from simple_nlsql.schema_explorer.state import ExplorerState
from simple_nlsql.schema_explorer.tools import ExplorerToolContext
from simple_nlsql.tests.test_explorer_sql_pack import _explorer_result_with_path

FIXTURES_DIR = Path(__file__).parent / "fixtures"
MERGE_SCHEMA_PATH = FIXTURES_DIR / "merge_schema.sql"


@pytest.fixture
def merge_context(tmp_path: Path) -> ExplorerToolContext:
    snapshot = write_snapshot_files(
        tmp_path / "merge",
        MERGE_SCHEMA_PATH.read_text(encoding="utf-8"),
        connection_id=10,
        company_code="test",
        database="testdb",
    )
    return ExplorerToolContext.from_snapshot(
        snapshot,
        ["oim_jobs", "invoices", "groups", "orders"],
    )


def test_grounded_evidence_emitted_on_ready_for_sql(merge_context: ExplorerToolContext):
    result = _explorer_result_with_path(merge_context)

    assert result.outcome == "ready_for_sql"
    assert result.grounded_evidence is not None
    assert result.grounded_evidence.fact_table
    assert result.grounded_evidence.evidence_reasoning
    assert result.grounded_evidence.source == "derived"


def test_derive_grounded_evidence_populates_join_path(merge_context: ExplorerToolContext):
    result = _explorer_result_with_path(merge_context)
    evidence = derive_grounded_evidence(result, question="Revenue by job")

    assert evidence is not None
    assert evidence.fact_table in result.observed_catalog
    if result.canonical_path and evidence.join_path:
        expected = format_join_path(result.canonical_path)
        assert evidence.join_path[0] == expected[0]


def test_infer_aggregation_function_count_question():
    assert infer_aggregation_function("how many open tickets") == "COUNT"
    assert infer_aggregation_function("total revenue by month") == "SUM"


def test_sql_pack_includes_grounded_evidence_section(merge_context: ExplorerToolContext):
    result = _explorer_result_with_path(merge_context)
    assert result.grounded_evidence is not None

    pack = build_sql_pack("Revenue by job", result, dialect="mysql")

    assert "## Grounded schema evidence" in pack
    assert result.grounded_evidence.fact_table in pack
    assert (
        result.grounded_evidence.metric_column in pack
        or "(row count)" in pack
    )


@pytest.mark.asyncio
async def test_bridge_sql_uses_grounded_evidence_as_primary_grain(merge_context: ExplorerToolContext):
    result = _explorer_result_with_path(merge_context)
    assert result.grounded_evidence is not None

    state = {
        "query": "Revenue by job",
        "schema_explorer_result": result.model_dump(),
        "effective_tables": list(merge_context.effective_tables),
    }

    with patch(
        "simple_nlsql.nodes.bridge_sql.adispatch_custom_event",
        new_callable=AsyncMock,
    ):
        updates = await bridge_sql_node(state)

    grains = updates.get("candidate_grains") or []
    assert grains
    assert grains[0]["fact_table"] == result.grounded_evidence.fact_table
    assert grains[0]["metric_column"] == result.grounded_evidence.metric_column
    assert (
        updates.get("grounded_evidence", {}).get("fact_table")
        == result.grounded_evidence.fact_table
    )


def test_grounded_evidence_absent_when_not_ready():
    merge_state = new_merge_state("snap-empty")
    request = ExplorerRequest(
        question="Revenue by job",
        snapshot_id="snap-empty",
        effective_tables=["orders"],
        company_code="test",
        connection_id=1,
    )
    result = build_explorer_result(
        state=ExplorerState(messages=[]),
        merge_state=merge_state,
        request=request,
        stats=ExplorerStats(),
        search_terms=["revenue"],
    )

    assert result.outcome == "schema_insufficient"
    assert result.grounded_evidence is None
