"""
Unit tests for Task 3: Preserve Document Relationship Claims (Data-Loss Prevention).
Tests locator metadata extraction, preservation of unresolved doc join claims, and agent3a routing.
"""

import pytest
from unittest.mock import AsyncMock, MagicMock
from knowledge_base.doc_context_extractor import (
    DocContext,
    ForeignKeyRelationship,
    extract_structured_context,
)
from knowledge_base.agents.agent3_relationships import agent3a_fk_mapper


@pytest.mark.asyncio
async def test_extract_structured_context_preserves_unresolved():
    """Test that extract_structured_context retains unresolved relationships with locators."""
    mock_llm = MagicMock()
    mock_structured_llm = AsyncMock()

    # Mock LLM returning 1 valid and 1 unresolved relationship
    mock_result = MagicMock()
    mock_result.table_descriptions = {"orders": "Orders table"}
    mock_result.column_hints = {}
    mock_result.relationships = [
        ForeignKeyRelationship(
            left_table="orders",
            left_column="customer_id",
            right_table="customers",
            right_column="id",
            reason="Explicit order customer join",
            page=2,
            heading="Schema Mapping",
        ),
        ForeignKeyRelationship(
            left_table="orders",
            left_column="unknown_fk",
            right_table="nonexistent_table",
            right_column="id",
            reason="Reference to external system",
            page=5,
        ),
    ]

    mock_structured_llm.ainvoke.return_value = mock_result
    mock_llm.with_structured_output.return_value = mock_structured_llm

    known_tables = {"orders", "customers"}
    doc_context = await extract_structured_context(
        segment_text="Sample text content for extraction",
        segment_name="sop_doc_v1.pdf",
        table_names=known_tables,
        llm=mock_llm,
    )

    assert len(doc_context.relationships) == 2

    # Check valid endpoint rel
    valid_rel = next(r for r in doc_context.relationships if r["left_column"] == "customer_id")
    assert valid_rel["_valid_endpoint"] is True
    assert valid_rel["_source_filename"] == "sop_doc_v1.pdf"
    assert valid_rel["_source_locator"]["document"] == "sop_doc_v1.pdf"
    assert valid_rel["_source_locator"]["page"] == 2
    assert valid_rel["_source_locator"]["heading"] == "Schema Mapping"

    # Check unresolved endpoint rel
    unres_rel = next(r for r in doc_context.relationships if r["left_column"] == "unknown_fk")
    assert unres_rel["_valid_endpoint"] is False
    assert unres_rel["right_table"] == "nonexistent_table"
    assert unres_rel["_source_locator"]["page"] == 5


def test_agent3a_fk_mapper_separates_valid_and_unresolved():
    """Test that agent3a_fk_mapper routes valid doc joins to relationships and unresolved joins to doc_unresolved_relationships."""
    tables = [
        {"table_name": "orders", "foreign_keys": []},
        {"table_name": "customers", "foreign_keys": []},
    ]

    doc_context = DocContext(
        relationships=[
            {
                "left_table": "orders",
                "left_column": "customer_id",
                "right_table": "customers",
                "right_column": "id",
                "reason": "Order belongs to customer",
                "_source_filename": "doc1.pdf",
                "_source_locator": {"document": "doc1.pdf", "page": 1},
                "_valid_endpoint": True,
            },
            {
                "left_table": "orders",
                "left_column": "legacy_vendor_code",
                "right_table": "vendors_legacy",
                "right_column": "code",
                "reason": "Order vendor legacy link",
                "_source_filename": "doc1.pdf",
                "_source_locator": {"document": "doc1.pdf", "page": 3},
                "_valid_endpoint": False,
            },
        ]
    )

    state = {
        "tables": tables,
        "doc_context": doc_context,
        "sop_doc_hashes": {"doc1.pdf": "hash12345"},
    }

    result_state = agent3a_fk_mapper(state)

    # Valid doc joins in relationships
    rels = result_state.get("relationships", [])
    doc_rels = [r for r in rels if r.get("origin") == "document"]
    assert len(doc_rels) == 1
    assert doc_rels[0]["left_table"] == "orders"
    assert doc_rels[0]["right_table"] == "customers"
    assert doc_rels[0]["_source_doc_hash"] == "hash12345"
    assert doc_rels[0]["_source_locator"]["page"] == 1

    # Unresolved doc joins in doc_unresolved_relationships
    unresolved = result_state.get("doc_unresolved_relationships", [])
    assert len(unresolved) == 1
    assert unresolved[0]["left_table"] == "orders"
    assert unresolved[0]["right_table"] == "vendors_legacy"
    assert unresolved[0]["_source_doc_hash"] == "hash12345"
    assert unresolved[0]["_source_locator"]["page"] == 3
    assert unresolved[0]["_valid_endpoint"] is False
