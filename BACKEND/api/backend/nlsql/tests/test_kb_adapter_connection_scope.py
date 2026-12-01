"""KBAdapter requires connection_id on schema retrieval (Phase 2 cutover)."""
import pytest

from nlsql.agent_core.kb_adapter import KBAdapter


@pytest.mark.asyncio
async def test_get_tables_raises_without_connection_id():
    with pytest.raises(ValueError, match="connection_id is required"):
        await KBAdapter().get_tables("orders", "MAVEN", "")


@pytest.mark.asyncio
async def test_get_similar_values_batch_raises_without_connection_id():
    items = [{"table": "orders", "column": "status", "value_hint": "open"}]
    with pytest.raises(ValueError, match="connection_id is required"):
        await KBAdapter().get_similar_values_batch(items, company_code="MAVEN", connection_id="")


@pytest.mark.asyncio
async def test_get_feedback_instructions_raises_without_connection_id():
    with pytest.raises(ValueError, match="connection_id is required"):
        await KBAdapter().get_feedback_instructions(
            "revenue rule", "MAVEN", connection_id=None,
        )


def test_migration_preserves_payload_index_types():
    from scripts.migrate_qdrant_connection_scope import _normalize_payload

    schema_payload = _normalize_payload(
        {}, kind="knowledge_base", company_code="MAVEN", connection_id=42,
    )
    value_payload = _normalize_payload(
        {}, kind="kb_values", company_code="MAVEN", connection_id=42,
    )

    assert schema_payload["connection_id"] == 42
    assert value_payload["connection_id"] == "42"
