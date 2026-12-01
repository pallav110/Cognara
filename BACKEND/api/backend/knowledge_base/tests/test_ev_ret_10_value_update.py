"""EV-RET-10: value fingerprint + replace-before-store on data-only refresh."""
import pytest
from unittest.mock import AsyncMock, patch

from knowledge_base.agents.value_fingerprint import (
    compute_values_fingerprint,
    tables_with_changed_fingerprints,
)
from knowledge_base.agents.agent_value_sampler import sample_and_store_values


def test_fingerprint_changes_when_value_renamed():
    before = [{"table": "orders", "column": "payment", "value": "voucher"}]
    after = [{"table": "orders", "column": "payment", "value": "supercard"}]
    assert compute_values_fingerprint(before) != compute_values_fingerprint(after)


def test_changed_tables_detects_drift():
    cur = {"orders": {"fingerprint": "aaa", "count": 1}}
    prev = {"orders": {"fingerprint": "bbb", "count": 1}}
    assert tables_with_changed_fingerprints(cur, prev) == ["orders"]


@pytest.mark.asyncio
async def test_sample_skips_store_when_fingerprint_unchanged():
    columns = [{
        "table": "orders", "column": "payment", "datatype": "varchar",
        "is_primary": False, "is_foreign": False, "is_identifier": False,
        "is_metric": False, "is_temporal": False,
    }]
    entries = [{"table": "orders", "column": "payment", "value": "voucher"}]
    fp = compute_values_fingerprint(entries)

    with patch(
        "knowledge_base.agents.agent_value_sampler.sample_distinct_values",
        new=AsyncMock(return_value=["voucher"]),
    ), patch(
        "knowledge_base.agents.agent_value_sampler.store_kb_values",
        new=AsyncMock(),
    ) as mock_store, patch(
        "knowledge_base.agents.agent_value_sampler.delete_kb_values_by_table",
        new=AsyncMock(),
    ) as mock_del:
        result = await sample_and_store_values(
            None, columns, "co", "1",
            replace_tables=["orders"],
            previous_fingerprint=fp,
            previous_table_fingerprints={"orders": {"fingerprint": fp, "count": 1}},
        )

    assert result["skipped"] is True
    assert result["reason"] == "fingerprint_unchanged"
    mock_store.assert_not_awaited()
    mock_del.assert_not_awaited()


@pytest.mark.asyncio
async def test_sample_deletes_table_before_store_when_value_changes():
    columns = [{
        "table": "orders", "column": "payment", "datatype": "varchar",
        "is_primary": False, "is_foreign": False, "is_identifier": False,
        "is_metric": False, "is_temporal": False,
    }]
    old_fp = compute_values_fingerprint(
        [{"table": "orders", "column": "payment", "value": "voucher"}]
    )

    with patch(
        "knowledge_base.agents.agent_value_sampler.sample_distinct_values",
        new=AsyncMock(return_value=["supercard"]),
    ), patch(
        "knowledge_base.agents.agent_value_sampler.store_kb_values",
        new=AsyncMock(return_value={"total": 1, "stored": 1, "failed": 0, "errors": [], "sampled_at": "t"}),
    ) as mock_store, patch(
        "knowledge_base.agents.agent_value_sampler.delete_kb_values_by_table",
        new=AsyncMock(return_value=1),
    ) as mock_del:
        result = await sample_and_store_values(
            None, columns, "co", "1",
            replace_tables=["orders"],
            previous_fingerprint=old_fp,
            previous_table_fingerprints={"orders": {"fingerprint": old_fp, "count": 1}},
            source_version="run_x",
        )

    mock_del.assert_awaited_once()
    assert mock_del.await_args.args[2] == ["orders"]
    mock_store.assert_awaited_once()
    assert result["skipped"] is False
    assert "orders" in (result.get("replaced_tables") or [])
