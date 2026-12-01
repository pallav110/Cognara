"""Tests for agent_value_sampler.py — candidate-column filtering, connection scoping,
and per-table rebuild."""
import pytest
from unittest.mock import AsyncMock, patch

from knowledge_base.agents.agent_value_sampler import (
    _is_candidate_column,
    _is_sensitive_column,
    sample_and_store_values,
    rebuild_values_for_table,
)


class TestSensitiveColumnExclusion:
    def test_email_excluded(self):
        assert _is_sensitive_column("customer_email") is True

    def test_phone_excluded(self):
        assert _is_sensitive_column("phone_number") is True

    def test_ssn_excluded(self):
        assert _is_sensitive_column("ssn") is True

    def test_ordinary_column_not_excluded(self):
        assert _is_sensitive_column("status") is False
        assert _is_sensitive_column("city") is False

    def test_candidate_column_skips_sensitive_string_column(self):
        col = {"table": "customers", "column": "email", "datatype": "varchar",
               "is_primary": False, "is_foreign": False, "is_identifier": False,
               "is_metric": False, "is_temporal": False}
        assert _is_candidate_column(col) is False

    def test_candidate_column_accepts_ordinary_string_column(self):
        col = {"table": "orders", "column": "city", "datatype": "varchar",
               "is_primary": False, "is_foreign": False, "is_identifier": False,
               "is_metric": False, "is_temporal": False}
        assert _is_candidate_column(col) is True


class TestConnectionScopedSampling:
    pytestmark = pytest.mark.asyncio

    async def test_sample_and_store_values_passes_connection_id_to_store(self):
        columns = [{"table": "orders", "column": "city", "datatype": "varchar",
                    "is_primary": False, "is_foreign": False, "is_identifier": False,
                    "is_metric": False, "is_temporal": False}]

        async def fake_sample(langchain_db, table, column, max_cardinality):
            return ["Bangalore", "Mumbai"]

        with patch("knowledge_base.agents.agent_value_sampler.sample_distinct_values", side_effect=fake_sample), \
             patch("knowledge_base.agents.agent_value_sampler.store_kb_values", new=AsyncMock(
                 return_value={"total": 2, "stored": 2, "failed": 0, "errors": []}
             )) as mock_store:
            await sample_and_store_values(langchain_db=None, columns=columns,
                                           company_code="co", connection_id="42")

        mock_store.assert_awaited_once()
        args, kwargs = mock_store.call_args
        assert args[1] == "co"
        assert args[2] == "42"

    async def test_rebuild_values_for_table_deletes_then_resamples_only_that_table(self):
        columns = [
            {"table": "orders", "column": "city", "datatype": "varchar",
             "is_primary": False, "is_foreign": False, "is_identifier": False,
             "is_metric": False, "is_temporal": False},
            {"table": "customers", "column": "region", "datatype": "varchar",
             "is_primary": False, "is_foreign": False, "is_identifier": False,
             "is_metric": False, "is_temporal": False},
        ]
        sampled_tables = []

        async def fake_sample_and_store(langchain_db, cols, company_code, connection_id, **kw):
            sampled_tables.extend(c["table"] for c in cols)
            return {"total": 0, "stored": 0, "failed": 0, "errors": []}

        with patch("knowledge_base.agents.agent_value_sampler.delete_kb_values_by_table",
                   new=AsyncMock(return_value=3)) as mock_delete, \
             patch("knowledge_base.agents.agent_value_sampler.sample_and_store_values",
                   side_effect=fake_sample_and_store):
            result = await rebuild_values_for_table(
                langchain_db=None, columns=columns, company_code="co",
                connection_id="42", table="orders",
            )

        mock_delete.assert_awaited_once_with("co", "42", ["orders"])
        assert sampled_tables == ["orders"]
        assert result["deleted_before_resample"] == 3
