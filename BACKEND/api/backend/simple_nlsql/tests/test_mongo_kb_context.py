"""Tests for Mongo optional KB context (fail-open)."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from simple_nlsql.mongo.kb_context import MongoKbContext, fetch_mongo_kb_context


@pytest.mark.asyncio
async def test_fetch_mongo_kb_context_disabled(monkeypatch) -> None:
    monkeypatch.setattr("simple_nlsql.mongo.kb_context.MONGO_KB_CONTEXT_ENABLED", False)
    ctx = await fetch_mongo_kb_context(
        question="revenue",
        company_code="ACME",
        connection_id=1,
    )
    assert ctx.text == ""
    assert ctx.reason == "disabled"


@pytest.mark.asyncio
async def test_fetch_mongo_kb_context_formats_metrics(monkeypatch) -> None:
    monkeypatch.setattr("simple_nlsql.mongo.kb_context.MONGO_KB_CONTEXT_ENABLED", True)

    metric = MagicMock()
    metric.metric_name = "order_revenue"
    metric.aggregation = "sum"
    metric.table = "orders"
    metric.description = "Sum of order totals"

    adapter = MagicMock()
    adapter.embedding_unavailable = False
    adapter.get_metrics = AsyncMock(return_value=[metric])
    adapter.get_business_rules = AsyncMock(return_value=[])

    with patch("nlsql.agent_core.kb_adapter.KBAdapter", return_value=adapter):
        ctx = await fetch_mongo_kb_context(
            question="total revenue",
            company_code="ACME",
            connection_id=42,
            collection_names=["orders"],
        )
    assert "order_revenue" in ctx.text
    assert ctx.degraded is False
    assert "order_revenue" in ctx.metric_names


@pytest.mark.asyncio
async def test_fetch_mongo_kb_context_embedding_unavailable(monkeypatch) -> None:
    monkeypatch.setattr("simple_nlsql.mongo.kb_context.MONGO_KB_CONTEXT_ENABLED", True)

    adapter = MagicMock()
    adapter.embedding_unavailable = True
    adapter.get_metrics = AsyncMock(side_effect=RuntimeError("429 quota"))
    adapter.get_business_rules = AsyncMock(return_value=[])

    with patch("nlsql.agent_core.kb_adapter.KBAdapter", return_value=adapter):
        ctx = await fetch_mongo_kb_context(
            question="total revenue",
            company_code="ACME",
            connection_id=42,
        )
    assert ctx.text == ""
    assert ctx.degraded is True
    assert ctx.reason == "embedding_unavailable"


def test_mongo_kb_context_dataclass_defaults() -> None:
    ctx = MongoKbContext()
    assert ctx.text == ""
    assert ctx.degraded is False
