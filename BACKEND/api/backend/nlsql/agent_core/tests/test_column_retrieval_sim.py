"""
Simulation tests for agent2 / KBColumnResult retrieval and formatting.

Bug fixed: agent2c did NOT write is_primary or is_foreign into structureddata.
The adapter read sd.get("is_primary", payload.get("is_primary", False)) but
neither location contained the value, so both flags were always False.
The context_assembler uses these flags to emit "PK" / "FK" hints — those
hints were never emitted before the fix.

Fix applied:
  1. agent2_columns.py — is_primary + is_foreign now written into structureddata.
  2. kb_adapter.py — removed incorrect payload top-level fallback; dropped dead
     `nullable` field from KBColumnResult (redundant with null_handling=STRICT).
  3. grounding._format_column_signals — now renders is_primary, is_foreign,
     aggregation alongside role.

Fixture source: synthetic_kb.py column records (agent2c exact format).

Run:
    cd backend && python -m pytest nlsql/agent_core/tests/test_column_retrieval_sim.py -v
"""
from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from nlsql.agent_core.grounding import _format_column_signals
from nlsql.agent_core.kb_adapter import KBAdapter
from nlsql.agent_core.kb_types import KBColumnResult
from nlsql.agent_core.tests.synthetic_kb import COMPANY_CODE, CONNECTION_ID

WRONG_COMPANY = "WRONG_CO"


# ---------------------------------------------------------------------------
# Formatter helper — mirrors context_assembler.py lines 703-728 exactly.
# Used to test formatter output without importing the full assembler.
# ---------------------------------------------------------------------------

def _format_col_intel(kb_columns: list[KBColumnResult]) -> list[str]:
    lines = []
    for c in kb_columns:
        dtype_up = c["datatype"].upper()
        col_lo = c["column"].lower()
        is_date = any(t in dtype_up for t in ("DATE", "TIME", "YEAR", "TIMESTAMP"))
        is_blob = any(t in dtype_up for t in ("BLOB", "BINARY", "VARBINARY"))
        is_fk = col_lo.endswith("_fk") or col_lo.endswith("_id") or col_lo == "id"
        if is_blob:
            continue
        hints: list[str] = []
        if c["role"] == "temporal" and is_date:
            hints.append("temporal")
        elif c["role"] in ("metric", "identifier"):
            hints.append(c["role"])
        agg = c["aggregation"]
        if agg not in ("NONE", "") and not (agg == "SUM" and is_fk):
            hints.append(f"agg={agg}")
        if c["null_handling"] == "COALESCE":
            hints.append("COALESCE_nulls")
        elif c["null_handling"] == "STRICT":
            hints.append("non-nullable")
        if c["is_primary"]:
            hints.append("PK")
        if c["is_foreign"]:
            hints.append("FK")
        if hints:
            lines.append(f"  {c['table']}.{c['column']} ({c['datatype']}): {', '.join(hints)}")
    return lines


# ===========================================================================
# Group 1 — Retrieval correctness (happy path)
# ===========================================================================

@pytest.mark.asyncio
async def test_get_columns_returns_pk_column(mock_qdrant, mock_gemini):
    """orders.order_id (PK) is returned by get_columns."""
    results = await KBAdapter().get_columns(["orders"], COMPANY_CODE, CONNECTION_ID)
    cols = {r["column"] for r in results}
    assert "order_id" in cols, "PK column order_id not returned"


@pytest.mark.asyncio
async def test_get_columns_pk_flag_is_true(mock_qdrant, mock_gemini):
    """is_primary is True for orders.order_id after the agent2c fix."""
    results = await KBAdapter().get_columns(["orders"], COMPANY_CODE, CONNECTION_ID)
    pk = next((r for r in results if r["column"] == "order_id"), None)
    assert pk is not None
    assert pk["is_primary"] is True, (
        "is_primary must be True for order_id. "
        "Likely cause: is_primary was not stored in structureddata by agent2c "
        "so sd.get('is_primary', False) returns False."
    )


@pytest.mark.asyncio
async def test_get_columns_fk_flag_is_true(mock_qdrant, mock_gemini):
    """is_foreign is True for orders.customer_id (FK column)."""
    results = await KBAdapter().get_columns(["orders"], COMPANY_CODE, CONNECTION_ID)
    fk = next((r for r in results if r["column"] == "customer_id" and r["table"] == "orders"), None)
    assert fk is not None
    assert fk["is_foreign"] is True, (
        "is_foreign must be True for orders.customer_id. "
        "Likely cause: is_foreign was not stored in structureddata."
    )


@pytest.mark.asyncio
async def test_get_columns_metric_role_and_aggregation(mock_qdrant, mock_gemini):
    """orders.order_amount has role=metric and aggregation=SUM."""
    results = await KBAdapter().get_columns(["orders"], COMPANY_CODE, CONNECTION_ID)
    amt = next((r for r in results if r["column"] == "order_amount"), None)
    assert amt is not None
    assert amt["role"] == "metric"
    assert amt["aggregation"] == "SUM"


@pytest.mark.asyncio
async def test_get_columns_temporal_role(mock_qdrant, mock_gemini):
    """orders.order_date has role=temporal."""
    results = await KBAdapter().get_columns(["orders"], COMPANY_CODE, CONNECTION_ID)
    dt = next((r for r in results if r["column"] == "order_date"), None)
    assert dt is not None
    assert dt["role"] == "temporal"


@pytest.mark.asyncio
async def test_get_columns_non_pk_fk_are_false(mock_qdrant, mock_gemini):
    """A regular column (status) has is_primary=False and is_foreign=False."""
    results = await KBAdapter().get_columns(["orders"], COMPANY_CODE, CONNECTION_ID)
    reg = next((r for r in results if r["column"] == "status"), None)
    assert reg is not None
    assert reg["is_primary"] is False
    assert reg["is_foreign"] is False


# ===========================================================================
# Group 2 — Key name regression
# ===========================================================================

@pytest.mark.asyncio
async def test_nullhandling_no_underscore_maps_to_null_handling(mock_qdrant, mock_gemini):
    """Agent2 stores 'nullhandling' (no underscore); adapter must read that key first.

    If the adapter reads sd.get('null_handling', ...) first it will always miss
    the stored value because the actual Qdrant key is 'nullhandling'.
    """
    results = await KBAdapter().get_columns(["orders"], COMPANY_CODE, CONNECTION_ID)
    strict_cols = [r for r in results if r["null_handling"] == "STRICT"]
    coalesce_cols = [r for r in results if r["null_handling"] == "COALESCE"]
    assert len(strict_cols) > 0, (
        "No columns with null_handling=STRICT returned. "
        "Likely cause: adapter reads sd.get('null_handling') but stored key is 'nullhandling'."
    )
    assert len(coalesce_cols) > 0, (
        "No columns with null_handling=COALESCE returned."
    )


@pytest.mark.asyncio
async def test_is_primary_reads_from_structureddata_not_payload_top_level(mock_qdrant, mock_gemini):
    """is_primary must be read from structureddata, not the Qdrant payload top level.

    The store layer never promotes is_primary to the top level, so
    payload.get('is_primary') is always None. The correct key is sd['is_primary'].
    """
    results = await KBAdapter().get_columns(["orders"], COMPANY_CODE, CONNECTION_ID)
    pk = next((r for r in results if r["column"] == "order_id"), None)
    assert pk is not None
    # If this is False, the adapter fell through to the wrong fallback.
    assert pk["is_primary"] is True, "is_primary read from wrong location (payload top level)"


# ===========================================================================
# Group 3 — Backward compatibility (legacy records without is_primary/is_foreign)
# ===========================================================================

@pytest.mark.asyncio
async def test_legacy_column_without_pk_fk_flags_returns_false(mock_qdrant, mock_gemini):
    """Records written before the agent2c fix lack is_primary/is_foreign in structureddata.

    The adapter must return False for both rather than raising KeyError.
    """
    results = await KBAdapter().get_columns(["orders"], COMPANY_CODE, CONNECTION_ID)
    legacy = next((r for r in results if r["column"] == "discount"), None)
    assert legacy is not None, "Legacy column 'discount' not returned"
    assert legacy["is_primary"] is False, "Missing is_primary should default to False"
    assert legacy["is_foreign"] is False, "Missing is_foreign should default to False"


@pytest.mark.asyncio
async def test_legacy_column_other_fields_still_correct(mock_qdrant, mock_gemini):
    """Legacy column with missing flags still returns correct role, aggregation, null_handling."""
    results = await KBAdapter().get_columns(["orders"], COMPANY_CODE, CONNECTION_ID)
    legacy = next((r for r in results if r["column"] == "discount"), None)
    assert legacy is not None
    assert legacy["role"] == "metric"
    assert legacy["aggregation"] == "SUM"
    assert legacy["null_handling"] == "COALESCE"


# ===========================================================================
# Group 4 — Table scoping isolation
# ===========================================================================

@pytest.mark.asyncio
async def test_get_columns_scoped_to_requested_tables(mock_qdrant, mock_gemini):
    """get_columns(['customers']) returns only customers columns, not orders columns."""
    results = await KBAdapter().get_columns(["customers"], COMPANY_CODE, CONNECTION_ID)
    tables = {r["table"] for r in results}
    assert "customers" in tables
    assert "orders" not in tables, "orders columns must not appear when only customers is requested"


@pytest.mark.asyncio
async def test_get_columns_empty_tables_returns_empty(mock_qdrant, mock_gemini):
    """Empty tables list returns [] without hitting Qdrant."""
    results = await KBAdapter().get_columns([], COMPANY_CODE, CONNECTION_ID)
    assert results == []


@pytest.mark.asyncio
async def test_get_columns_wrong_company_returns_empty(mock_qdrant, mock_gemini):
    """Wrong company code returns empty list."""
    results = await KBAdapter().get_columns(["orders"], WRONG_COMPANY, CONNECTION_ID)
    assert results == []


@pytest.mark.asyncio
async def test_get_columns_result_has_no_missing_table_or_column(mock_qdrant, mock_gemini):
    """Validity filter ensures no result has empty table or column."""
    results = await KBAdapter().get_columns(["orders", "customers"], COMPANY_CODE, CONNECTION_ID)
    for r in results:
        assert r["table"], f"Empty table in result: {r}"
        assert r["column"], f"Empty column in result: {r}"


# ===========================================================================
# Group 5 — Formatter tests (self-contained, no Qdrant needed)
# ===========================================================================

def _make_col(**kwargs) -> KBColumnResult:
    defaults: KBColumnResult = {
        "table": "orders", "column": "col", "datatype": "VARCHAR(50)",
        "role": "regular", "aggregation": "NONE", "null_handling": "IGNORE",
        "is_primary": False, "is_foreign": False, "confidence": 0.9,
    }
    defaults.update(kwargs)  # type: ignore[arg-type]
    return defaults


def test_formatter_pk_hint_emitted():
    """PK column produces 'PK' hint in formatted output."""
    cols = [_make_col(column="order_id", datatype="INT", role="identifier",
                      aggregation="COUNT", null_handling="STRICT", is_primary=True)]
    lines = _format_col_intel(cols)
    assert lines, "No lines emitted for PK column"
    assert "PK" in lines[0], f"'PK' hint missing in: {lines[0]}"


def test_formatter_fk_hint_emitted():
    """FK column produces 'FK' hint in formatted output."""
    cols = [_make_col(column="customer_id", datatype="INT", role="identifier",
                      aggregation="COUNT", null_handling="IGNORE", is_foreign=True)]
    lines = _format_col_intel(cols)
    assert lines, "No lines emitted for FK column"
    assert "FK" in lines[0], f"'FK' hint missing in: {lines[0]}"


def test_formatter_coalesce_null_handling_hint():
    """COALESCE null_handling produces 'COALESCE_nulls' hint."""
    cols = [_make_col(column="order_amount", datatype="DECIMAL(10,2)", role="metric",
                      aggregation="SUM", null_handling="COALESCE")]
    lines = _format_col_intel(cols)
    assert lines
    assert "COALESCE_nulls" in lines[0], f"'COALESCE_nulls' missing in: {lines[0]}"


def test_formatter_strict_null_handling_hint():
    """STRICT null_handling produces 'non-nullable' hint."""
    cols = [_make_col(column="order_id", datatype="INT", role="identifier",
                      aggregation="COUNT", null_handling="STRICT", is_primary=True)]
    lines = _format_col_intel(cols)
    assert lines
    assert "non-nullable" in lines[0], f"'non-nullable' missing in: {lines[0]}"


def test_formatter_temporal_hint_with_date_type():
    """Temporal role + DATE datatype produces 'temporal' hint."""
    cols = [_make_col(column="order_date", datatype="DATE", role="temporal",
                      aggregation="NONE", null_handling="STRICT")]
    lines = _format_col_intel(cols)
    assert lines
    assert "temporal" in lines[0], f"'temporal' hint missing in: {lines[0]}"


def test_formatter_blob_column_suppressed():
    """BLOB column is completely suppressed — no line emitted."""
    cols = [_make_col(column="notes", datatype="BLOB", role="regular")]
    lines = _format_col_intel(cols)
    assert lines == [], "BLOB column must produce no output line"


def test_formatter_no_hints_column_suppressed():
    """Regular column with no role/agg/null hints produces no output line."""
    cols = [_make_col(column="status", datatype="VARCHAR(50)", role="regular",
                      aggregation="NONE", null_handling="IGNORE")]
    lines = _format_col_intel(cols)
    assert lines == [], "Column with no hints must be suppressed"


def test_formatter_empty_kb_columns_returns_empty():
    """Empty kb_columns list produces no lines."""
    assert _format_col_intel([]) == []


def test_formatter_pk_and_fk_both_present():
    """Column with both is_primary and is_foreign shows both hints (edge case)."""
    cols = [_make_col(column="id", datatype="INT", role="identifier",
                      aggregation="COUNT", null_handling="STRICT",
                      is_primary=True, is_foreign=True)]
    lines = _format_col_intel(cols)
    assert lines
    assert "PK" in lines[0]
    assert "FK" in lines[0]


def test_formatter_pk_was_always_false_before_fix():
    """Regression guard: if is_primary=False, 'PK' must NOT appear in output.

    Before the fix is_primary was always False, so 'PK' was never emitted.
    This test confirms the formatter suppresses 'PK' when the flag is False.
    """
    cols = [_make_col(column="order_id", datatype="INT", role="identifier",
                      aggregation="COUNT", null_handling="STRICT", is_primary=False)]
    lines = _format_col_intel(cols)
    # May or may not have a line, but if it does, "PK" must not be there
    for line in lines:
        assert "PK" not in line, f"'PK' appeared with is_primary=False: {line}"


# ===========================================================================
# Group 6 — grounding._format_column_signals (now renders PK/FK/aggregation)
# ===========================================================================

def _sig(**kwargs) -> dict:
    """Minimal column signal dict (same shape as KBColumnResult)."""
    return {
        "table": "orders", "column": "col", "datatype": "INT",
        "role": "regular", "aggregation": "NONE",
        "is_primary": False, "is_foreign": False,
        **kwargs,
    }


def test_grounding_formatter_pk_hint():
    """PK column shows 'PK' in grounding column signal line."""
    line = _format_column_signals([_sig(column="order_id", is_primary=True)])
    assert "PK" in line, f"'PK' missing in grounding line: {line!r}"


def test_grounding_formatter_fk_hint():
    """FK column shows 'FK' in grounding column signal line."""
    line = _format_column_signals([_sig(column="customer_id", is_foreign=True)])
    assert "FK" in line, f"'FK' missing in grounding line: {line!r}"


def test_grounding_formatter_aggregation_hint():
    """Metric column with aggregation shows 'agg=SUM' in grounding line."""
    line = _format_column_signals([_sig(column="order_amount", role="metric", aggregation="SUM")])
    assert "agg=SUM" in line, f"'agg=SUM' missing in grounding line: {line!r}"


def test_grounding_formatter_aggregation_none_suppressed():
    """aggregation=NONE is not emitted — avoids noise in the grounding context."""
    line = _format_column_signals([_sig(column="status", role="regular", aggregation="NONE")])
    assert "agg=" not in line, f"'agg=NONE' must not appear in: {line!r}"


def test_grounding_formatter_role_still_present():
    """role= is still rendered alongside the new hints."""
    line = _format_column_signals([_sig(column="order_amount", role="metric", aggregation="SUM")])
    assert "role=metric" in line, f"'role=metric' missing in: {line!r}"


def test_grounding_formatter_schema_cache_signal_no_pk_fk():
    """Schema-cache signals lack is_primary/is_foreign — no PK/FK emitted, no crash."""
    bare_signal = {"table": "orders", "column": "status", "datatype": "VARCHAR(50)"}
    line = _format_column_signals([bare_signal])
    assert "orders.status" in line
    assert "PK" not in line
    assert "FK" not in line


def test_grounding_formatter_deduplicates_columns():
    """Duplicate (table, column) pairs produce only one line."""
    sigs = [_sig(column="order_id"), _sig(column="order_id")]
    lines = _format_column_signals(sigs).splitlines()
    assert len(lines) == 1, f"Expected 1 line, got {len(lines)}"


def test_grounding_formatter_empty_returns_sentinel():
    """Empty column signals returns the sentinel string."""
    result = _format_column_signals([])
    assert result == "(no column signals retrieved)"


# ===========================================================================
# Group 7 — Graceful failure
# ===========================================================================

@pytest.mark.asyncio
async def test_get_columns_returns_empty_on_qdrant_failure():
    """get_columns must return [] on Qdrant errors — never raise."""
    failing_client = MagicMock()
    failing_client.scroll.side_effect = RuntimeError("Qdrant unavailable")
    with patch("nlsql.agent_core.kb_adapter.get_qdrant_client", return_value=failing_client):
        results = await KBAdapter().get_columns(["orders"], COMPANY_CODE, CONNECTION_ID)
        assert results == []


@pytest.mark.asyncio
async def test_get_columns_by_query_returns_empty_on_qdrant_failure():
    """get_columns_by_query must return [] on Qdrant errors — never raise."""
    failing_client = MagicMock()
    failing_client.query_points.side_effect = RuntimeError("Qdrant unavailable")
    failing_client.scroll.side_effect = RuntimeError("Qdrant unavailable")
    with patch("nlsql.agent_core.kb_adapter.get_qdrant_client", return_value=failing_client), \
         patch("nlsql.agent_core.kb_adapter.get_gemini_embeddings", return_value=[[0.0] * 768]):
        results = await KBAdapter().get_columns_by_query("revenue", COMPANY_CODE, CONNECTION_ID)
        assert results == []
