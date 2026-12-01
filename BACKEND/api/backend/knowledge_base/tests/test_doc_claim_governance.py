"""
Unit & Integration Test for KB Pipeline Segment 1 Document Claim Governance Fixes.

Validates:
1. Agent 3A assigns calibrated confidence (0.70) & is_ddl_backed=False to unverified doc claims.
2. Agent 3A assigns confidence=1.0 & is_ddl_backed=True to doc claims backed by DDL FKs.
3. Agent 3F includes unverified doc claims in candidate pools and emits JoinQuestions for collisions.
4. relationship_validator returns status="clarification_required" and finding_code="document_claim_unverified" for unverified document claims.
5. SchemaCatalog.add_foreign_keys populates DDL FKs correctly.
"""

import pytest
import asyncio
from types import SimpleNamespace
from knowledge_base.agents.agent3_relationships import (
    agent3a_fk_mapper,
    agent3f_join_clarification_queue_emitter,
)
from knowledge_base.governance.relationship_validator import validate_relationship_candidate
from knowledge_base.governance.schema_catalog import SchemaCatalog


def test_agent3a_document_claim_confidence_calibration():
    tables = [
        {
            "table_name": "contact_type_relations",
            "columns": [{"name": "contact_type_fk", "type": "INT"}],
            "foreign_keys": [],
        },
        {
            "table_name": "contact_types",
            "columns": [{"name": "contact_type_id", "type": "INT"}],
            "foreign_keys": [],
        },
        {
            "table_name": "contacts",
            "columns": [{"name": "contact_id", "type": "INT"}],
            "foreign_keys": [],
        },
        {
            "table_name": "orders",
            "columns": [{"name": "user_id", "type": "INT"}],
            "foreign_keys": [
                {"column": "user_id", "ref_table": "users", "ref_column": "id"}
            ],
        },
        {
            "table_name": "users",
            "columns": [{"name": "id", "type": "INT"}],
            "foreign_keys": [],
        },
    ]

    doc_context = SimpleNamespace(
        relationships=[
            # Unverified document claim
            {
                "left_table": "contact_type_relations",
                "left_column": "contact_type_fk",
                "right_table": "contacts",
                "right_column": "contact_id",
                "reason": "Doc states contact_type_fk joins contacts",
            },
            # DDL-backed document claim
            {
                "left_table": "orders",
                "left_column": "user_id",
                "right_table": "users",
                "right_column": "id",
                "reason": "Doc states orders.user_id joins users.id",
            },
        ]
    )

    state = {
        "tables": tables,
        "doc_context": doc_context,
    }

    res_state = agent3a_fk_mapper(state)
    rels = res_state["relationships"]

    # Locate unverified doc claim
    unverified = next(
        r for r in rels
        if r.get("left_table") == "contact_type_relations" and r.get("origin") == "document"
    )
    assert unverified["confidence"] == 0.70
    assert unverified["is_ddl_backed"] is False

    # Locate DDL-backed doc claim
    ddl_backed = next(
        r for r in rels
        if r.get("left_table") == "orders" and r.get("origin") == "document"
    )
    assert ddl_backed["confidence"] == 1.0
    assert ddl_backed["is_ddl_backed"] is True


@pytest.mark.asyncio
async def test_agent3f_emits_join_question_for_doc_claim_collision():
    tables = [
        {"table_name": "contact_type_relations", "tablename": "contact_type_relations"},
        {"table_name": "contact_types", "tablename": "contact_types"},
        {"table_name": "contacts", "tablename": "contacts"},
    ]
    columns = [
        {"table": "contact_type_relations", "column": "contact_type_fk", "datatype": "INT"},
        {"table": "contact_types", "column": "contact_type_id", "datatype": "INT"},
        {"table": "contacts", "column": "contact_id", "datatype": "INT"},
    ]
    relationships_all = [
        # Incorrect document claim
        {
            "left_table": "contact_type_relations",
            "left_column": "contact_type_fk",
            "right_table": "contacts",
            "right_column": "contact_id",
            "origin": "document",
            "confidence": 0.70,
            "is_ddl_backed": False,
            "reason": "Doc claim",
        },
        # Correct heuristic claim
        {
            "left_table": "contact_type_relations",
            "left_column": "contact_type_fk",
            "right_table": "contact_types",
            "right_column": "contact_type_id",
            "origin": "heuristic",
            "confidence": 0.75,
            "reason": "Heuristic match",
        },
    ]

    state = {
        "tables": tables,
        "columns": columns,
        "relationships_all": relationships_all,
        "coverage_report": {},
    }

    res_state = await agent3f_join_clarification_queue_emitter(state)
    queue = res_state.get("join_clarification_queue", [])

    assert len(queue) >= 1
    jq = next(
        q for q in queue
        if q.left_table == "contact_type_relations" and q.left_column == "contact_type_fk"
    )
    # Check that both candidate targets are offered in the question
    target_tables = {cand.right_table for cand in jq.candidate_targets}
    assert "contacts" in target_tables
    assert "contact_types" in target_tables


def test_relationship_validator_unverified_doc_claim():
    snapshot = {
        "tables": {
            "contact_type_relations": {
                "columns": [{"name": "contact_type_fk", "type": "INT"}]
            },
            "contacts": {
                "columns": [{"name": "contact_id", "type": "INT"}]
            },
        }
    }
    catalog = SchemaCatalog.from_snapshot(snapshot)

    doc_candidate = {
        "left_table": "contact_type_relations",
        "left_column": "contact_type_fk",
        "right_table": "contacts",
        "right_column": "contact_id",
        "origin": "document",
        "edge_type": "FK",
        "confidence": 0.70,
        "is_ddl_backed": False,
    }

    val_res = validate_relationship_candidate(catalog, doc_candidate)
    assert val_res.status == "clarification_required"
    assert val_res.finding_code == "document_claim_unverified"


def test_schema_catalog_add_foreign_keys():
    snapshot = {
        "tables": {
            "orders": {"columns": [{"name": "user_id", "type": "INT"}]},
            "users": {"columns": [{"name": "id", "type": "INT"}]},
        }
    }
    catalog = SchemaCatalog.from_snapshot(snapshot)
    assert len(catalog.foreign_keys) == 0

    catalog.add_foreign_keys([
        {
            "left_table": "orders",
            "left_column": "user_id",
            "right_table": "users",
            "right_column": "id",
        }
    ])

    assert len(catalog.foreign_keys) == 1
    fk = catalog.foreign_keys[0]
    assert fk.left_table == "orders"
    assert fk.left_columns == ["user_id"]
    assert fk.right_table == "users"
    assert fk.right_columns == ["id"]

    # Verify that validator accepts candidate after add_foreign_keys
    doc_candidate = {
        "left_table": "orders",
        "left_column": "user_id",
        "right_table": "users",
        "right_column": "id",
        "origin": "document",
        "edge_type": "FK",
        "confidence": 1.0,
    }
    val_res = validate_relationship_candidate(catalog, doc_candidate)
    assert val_res.status == "accepted"
    assert val_res.finding_code == "declared_fk_valid"
