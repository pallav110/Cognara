"""
Tests for the get_derived_logic() field-name fix.

Bug fixed: agent6 stores SQL expressions under structureddata.sql_case_when but the
adapter was reading sd.get("bound") which always returned "" (empty string), causing
every derived-logic record to be silently discarded.

Also fixed: output_column is optional in agent6 (null for rule-style derived logic).
The validity filter was changed from `r["output_column"] and r["bound"]` to `r["bound"]`
so records with null output_column are now included.

Synthetic KB records used (from synthetic_kb.py):

  Legacy format (flat "bound" key):
    - output_column="net_amount", bound="CASE WHEN discount > 0 ..."
    → backward compat: old KB data still works

  New agent6 format (structureddata.sql_case_when, NO flat "bound"):
    - output_column="tax_inclusive_amount", sql_case_when="CASE WHEN tax_rate > 0 ..."
    → tests the field-name fix: this record was silently dropped before the fix

  Null output_column format (rule-style):
    - output_column=None, sql_case_when="CASE WHEN status = 'pending' ..."
    → tests that records with null output_column are now returned

Run:
    cd backend && python -m pytest nlsql/agent_core/tests/test_derived_logic_fix.py -v
"""
from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from nlsql.agent_core.kb_adapter import KBAdapter
from nlsql.agent_core.tests.synthetic_kb import COMPANY_CODE, CONNECTION_ID

WRONG_COMPANY = "WRONG_CO"


# ===========================================================================
# Agent6 format — structureddata.sql_case_when
# ===========================================================================

@pytest.mark.asyncio
async def test_derived_logic_returns_agent6_sql_case_when_record(mock_qdrant, mock_gemini):
    """Records whose SQL expression is stored in structureddata.sql_case_when are returned.

    Before the fix, sd.get("bound") returned "" for these records, causing them to be
    discarded by the `valid = [r for r in results if r["output_column"] and r["bound"]]` filter.
    """
    results = await KBAdapter().get_derived_logic("tax inclusive amount", ["orders"], COMPANY_CODE, CONNECTION_ID)

    output_cols = {r["output_column"] for r in results}
    assert "tax_inclusive_amount" in output_cols, (
        "Expected agent6-format record with output_column='tax_inclusive_amount'. "
        "This indicates get_derived_logic is still reading sd.get('bound') instead of "
        "sd.get('sql_case_when')."
    )


@pytest.mark.asyncio
async def test_derived_logic_bound_contains_sql_case_when_expression(mock_qdrant, mock_gemini):
    """The 'bound' field on the returned result contains the CASE WHEN expression."""
    results = await KBAdapter().get_derived_logic("tax inclusive amount", ["orders"], COMPANY_CODE, CONNECTION_ID)

    tax_rec = next(
        (r for r in results if r["output_column"] == "tax_inclusive_amount"),
        None,
    )
    assert tax_rec is not None
    assert "CASE WHEN" in tax_rec["bound"], "bound must contain the CASE WHEN expression"
    assert "tax_rate" in tax_rec["bound"], "bound must reference the tax_rate column"
    assert "order_amount" in tax_rec["bound"], "bound must reference the order_amount column"


# ===========================================================================
# Backward compatibility — flat "bound" field (old KB format)
# ===========================================================================

@pytest.mark.asyncio
async def test_derived_logic_backward_compat_flat_bound_field(mock_qdrant, mock_gemini):
    """Records using the old flat 'bound' payload key are still returned.

    The fix reads sd.get('sql_case_when', sd.get('bound', payload.get('bound', '')))
    so existing KB data is not broken.
    """
    results = await KBAdapter().get_derived_logic("calculate net amount", ["orders"], COMPANY_CODE, CONNECTION_ID)

    output_cols = {r["output_column"] for r in results}
    assert "net_amount" in output_cols, (
        "Expected legacy record with output_column='net_amount' (stored as flat 'bound' key). "
        "Backward compatibility is broken."
    )


@pytest.mark.asyncio
async def test_derived_logic_legacy_bound_contains_discount_formula(mock_qdrant, mock_gemini):
    """Legacy record's bound field contains the discount calculation."""
    results = await KBAdapter().get_derived_logic("net amount after discount", ["orders"], COMPANY_CODE, CONNECTION_ID)

    legacy = next((r for r in results if r["output_column"] == "net_amount"), None)
    assert legacy is not None
    assert "discount" in legacy["bound"], "Legacy bound should reference discount"
    assert "order_amount" in legacy["bound"], "Legacy bound should reference order_amount"


# ===========================================================================
# Null output_column — rule-style derived logic
# ===========================================================================

@pytest.mark.asyncio
async def test_derived_logic_returns_null_output_column_records(mock_qdrant, mock_gemini):
    """Records with output_column=None are returned (only bound is required).

    Before the fix, the validity filter was `r['output_column'] and r['bound']`.
    Since `None` is falsy, records with null output_column were discarded.
    After the fix: `valid = [r for r in results if r['bound']]`
    """
    results = await KBAdapter().get_derived_logic("overdue orders status", ["orders"], COMPANY_CODE, CONNECTION_ID)

    null_output = [r for r in results if not r["output_column"]]
    assert len(null_output) > 0, (
        "Expected at least one record with null output_column (rule-style derived logic). "
        "This indicates the validity filter still requires output_column."
    )


@pytest.mark.asyncio
async def test_derived_logic_null_output_record_has_nonempty_bound(mock_qdrant, mock_gemini):
    """A record with null output_column must still have a non-empty bound expression."""
    results = await KBAdapter().get_derived_logic("overdue orders", ["orders"], COMPANY_CODE, CONNECTION_ID)

    null_output = [r for r in results if not r["output_column"]]
    assert len(null_output) > 0
    for r in null_output:
        assert r["bound"], "null-output records must have a non-empty CASE WHEN expression"
        assert "CASE WHEN" in r["bound"], "bound should be a CASE WHEN expression"


# ===========================================================================
# All three records together
# ===========================================================================

@pytest.mark.asyncio
async def test_derived_logic_all_three_records_returned(mock_qdrant, mock_gemini):
    """All 3 derived_logic records in synthetic KB are returned: legacy, agent6, null-output."""
    results = await KBAdapter().get_derived_logic("derived logic orders", ["orders"], COMPANY_CODE, CONNECTION_ID)

    output_cols = {r["output_column"] for r in results}
    assert "net_amount" in output_cols, "Missing legacy record (net_amount)"
    assert "tax_inclusive_amount" in output_cols, "Missing agent6 record (tax_inclusive_amount)"
    # null-output record has output_column=None
    has_null = any(not r["output_column"] for r in results)
    assert has_null, "Missing null-output rule-style record"


@pytest.mark.asyncio
async def test_derived_logic_all_records_have_nonempty_bound(mock_qdrant, mock_gemini):
    """Every returned record has a non-empty bound field."""
    results = await KBAdapter().get_derived_logic("derived logic orders", ["orders"], COMPANY_CODE, CONNECTION_ID)

    assert len(results) > 0
    for r in results:
        assert r["bound"], f"Empty bound in record: output_column={r['output_column']}"


@pytest.mark.asyncio
async def test_derived_logic_no_duplicates(mock_qdrant, mock_gemini):
    """Deduplication prevents returning the same expression twice."""
    results = await KBAdapter().get_derived_logic("orders", ["orders"], COMPANY_CODE, CONNECTION_ID)

    # Key is (table, output_column, bound[:80])
    keys = [(r["table"], r["output_column"], r["bound"][:80]) for r in results]
    assert len(keys) == len(set(keys)), f"Duplicate derived logic records found: {keys}"


# ===========================================================================
# Affected columns
# ===========================================================================

@pytest.mark.asyncio
async def test_derived_logic_affected_columns_is_list(mock_qdrant, mock_gemini):
    """affected_columns is always a list."""
    results = await KBAdapter().get_derived_logic("orders", ["orders"], COMPANY_CODE, CONNECTION_ID)

    for r in results:
        assert isinstance(r["affected_columns"], list), (
            f"affected_columns must be a list, got {type(r['affected_columns'])}"
        )


@pytest.mark.asyncio
async def test_derived_logic_agent6_record_affected_columns(mock_qdrant, mock_gemini):
    """Agent6-format record has correct affected_columns."""
    results = await KBAdapter().get_derived_logic("tax inclusive", ["orders"], COMPANY_CODE, CONNECTION_ID)

    tax_rec = next((r for r in results if r["output_column"] == "tax_inclusive_amount"), None)
    assert tax_rec is not None
    assert "order_amount" in tax_rec["affected_columns"]
    assert "tax_rate" in tax_rec["affected_columns"]


# ===========================================================================
# Isolation / edge cases
# ===========================================================================

@pytest.mark.asyncio
async def test_derived_logic_empty_on_unknown_table(mock_qdrant, mock_gemini):
    """Unknown table returns empty list."""
    results = await KBAdapter().get_derived_logic("net amount", ["nonexistent_xyz"], COMPANY_CODE, CONNECTION_ID)

    assert results == []


@pytest.mark.asyncio
async def test_derived_logic_empty_on_no_tables(mock_qdrant, mock_gemini):
    """Empty tables list returns empty list without hitting Qdrant."""
    results = await KBAdapter().get_derived_logic("net amount", [], COMPANY_CODE, CONNECTION_ID)

    assert results == []


@pytest.mark.asyncio
async def test_derived_logic_empty_on_wrong_company(mock_qdrant, mock_gemini):
    """Wrong company code returns empty list."""
    results = await KBAdapter().get_derived_logic("net amount", ["orders"], WRONG_COMPANY, CONNECTION_ID)

    assert results == []


# ===========================================================================
# Graceful failure
# ===========================================================================

@pytest.mark.asyncio
async def test_derived_logic_returns_empty_on_qdrant_failure():
    """KBAdapter.get_derived_logic must return [] on Qdrant errors — never raise."""
    failing_client = MagicMock()
    failing_client.query_points.side_effect = RuntimeError("Qdrant unavailable")
    failing_client.scroll.side_effect = RuntimeError("Qdrant unavailable")

    with patch("nlsql.agent_core.kb_adapter.get_qdrant_client", return_value=failing_client), \
         patch("nlsql.agent_core.kb_adapter.get_gemini_embeddings", return_value=[[0.0] * 768]):
        results = await KBAdapter().get_derived_logic("orders", ["orders"], COMPANY_CODE, CONNECTION_ID)
        assert results == []
