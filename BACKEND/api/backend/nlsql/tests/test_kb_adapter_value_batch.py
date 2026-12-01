"""Tests for KBAdapter.get_similar_values_batch — batched embedding for multiple
filter-value lookups in one grounding_node pass."""
import pytest
from unittest.mock import MagicMock, patch

from nlsql.agent_core.kb_adapter import KBAdapter

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _run_thread_work_inline(monkeypatch):
    async def _inline(function, *args, **kwargs):
        return function(*args, **kwargs)

    monkeypatch.setattr("nlsql.agent_core.kb_adapter.asyncio.to_thread", _inline)


def _mock_point(table, column, value, score):
    p = MagicMock()
    p.payload = {"table": table, "column": column, "value": value}
    p.score = score
    return p


class TestGetSimilarValuesBatch:
    async def test_empty_items_returns_empty_without_embedding_call(self):
        with patch("nlsql.agent_core.kb_adapter.get_gemini_embeddings") as mock_embed:
            result = await KBAdapter().get_similar_values_batch([], company_code="co", connection_id="1")
        assert result == []
        mock_embed.assert_not_called()

    @patch("nlsql.agent_core.kb_adapter.get_qdrant_client")
    @patch("nlsql.agent_core.kb_adapter.get_gemini_embeddings")
    async def test_single_embedding_call_for_multiple_items(self, mock_embed, mock_get_client):
        mock_embed.return_value = [[0.1] * 768, [0.2] * 768]
        mock_client = MagicMock()
        mock_client.collection_exists.return_value = True
        mock_client.query_points.side_effect = [
            MagicMock(points=[_mock_point("orders", "city", "Bangalore", 0.82)]),
            MagicMock(points=[_mock_point("orders", "status", "shipped", 0.9)]),
        ]
        mock_get_client.return_value = mock_client

        items = [
            {"table": "orders", "column": "city", "value_hint": "Bengaluru"},
            {"table": "orders", "column": "status", "value_hint": "shipped"},
        ]
        result = await KBAdapter().get_similar_values_batch(items, company_code="co", connection_id="1")

        # One embedding call covering both value_hints, not one call per item.
        mock_embed.assert_called_once_with(["Bengaluru", "shipped"], task_type="RETRIEVAL_QUERY")
        assert len(result) == 2
        assert result[0][0]["value"] == "Bangalore"
        assert result[1][0]["value"] == "shipped"

    @patch("nlsql.agent_core.kb_adapter.get_qdrant_client")
    @patch("nlsql.agent_core.kb_adapter.get_gemini_embeddings")
    async def test_missing_collection_returns_empty_lists(self, mock_embed, mock_get_client):
        mock_embed.return_value = [[0.1] * 768]
        mock_client = MagicMock()
        mock_client.collection_exists.return_value = False
        mock_get_client.return_value = mock_client

        items = [{"table": "orders", "column": "city", "value_hint": "Bengaluru"}]
        result = await KBAdapter().get_similar_values_batch(items, company_code="co", connection_id="1")
        assert result == [[]]

    @patch("nlsql.agent_core.kb_adapter.get_qdrant_client")
    @patch("nlsql.agent_core.kb_adapter.get_gemini_embeddings")
    async def test_failure_returns_empty_lists_parallel_to_items(self, mock_embed, mock_get_client):
        mock_embed.side_effect = RuntimeError("embedding API down")
        items = [
            {"table": "orders", "column": "city", "value_hint": "Bengaluru"},
            {"table": "orders", "column": "status", "value_hint": "shipped"},
        ]
        result = await KBAdapter().get_similar_values_batch(items, company_code="co", connection_id="1")
        assert result == [[], []]
