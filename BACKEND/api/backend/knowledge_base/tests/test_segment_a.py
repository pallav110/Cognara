"""
Tests for Segment A Execution Wrapper and LangGraph Pipeline Segment A.

Validates:
1. build_segment_a_pipeline constructs the expected LangGraph.
2. run_segment_a executes Agent 0-3 + Profiler.
3. RDBMS staging of entities (tables, columns) and relationships (joins) as pending_review.
4. Serializing uncertain joins into kb_hitl_queue as pending questions.
5. Updating kb_pipeline_artifacts status to waiting_for_input and current_gate to join_clarification.
6. SegmentResult contract compliance.

Run with: pytest backend/knowledge_base/tests/test_segment_a.py -v -s
"""
import asyncio
import json
import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from knowledge_base.hitl.schemas import RunPlan, SegmentResult, JoinQuestion, JoinCandidate
from knowledge_base.orchestrator.langgraph_pipeline import build_segment_a_pipeline
from knowledge_base.orchestrator.segments import run_segment_a


def test_build_segment_a_pipeline():
    """Verify that build_segment_a_pipeline compiles a valid StateGraph."""
    app = build_segment_a_pipeline()
    assert app is not None
    # Verify nodes in graph
    nodes = app.nodes.keys() if hasattr(app, "nodes") else []
    # LangGraph compiled graph contains node names
    assert "agent0" in app.builder.nodes or "agent0" in str(nodes)
    assert "agent1" in app.builder.nodes or "agent1" in str(nodes)
    assert "agent2_structural" in app.builder.nodes or "agent2_structural" in str(nodes)
    assert "categorical_profiler" in app.builder.nodes or "categorical_profiler" in str(nodes)
    assert "agent2_enricher" in app.builder.nodes or "agent2_enricher" in str(nodes)
    assert "agent3" in app.builder.nodes or "agent3" in str(nodes)


@pytest.mark.asyncio
async def test_pipeline_artifact_create_recovers_from_concurrent_insert():
    from sqlalchemy.exc import IntegrityError
    from knowledge_base.orchestrator.segments import _get_or_create_pipeline_artifact
    from models import KBPipelineArtifact

    missing_result = MagicMock()
    missing_result.scalar_one_or_none.return_value = None
    existing_artifact = KBPipelineArtifact(company_code="TEST_COMP", connection_id=1)
    existing_result = MagicMock()
    existing_result.scalar_one_or_none.return_value = existing_artifact

    class NestedTransaction:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, traceback):
            return False

    mock_session = MagicMock()
    mock_session.execute = AsyncMock(side_effect=[missing_result, existing_result])
    mock_session.begin_nested.return_value = NestedTransaction()
    mock_session.flush = AsyncMock(
        side_effect=IntegrityError("INSERT", {}, Exception("duplicate"))
    )

    artifact = await _get_or_create_pipeline_artifact(
        mock_session,
        company_code="TEST_COMP",
        connection_id=1,
    )

    assert artifact is existing_artifact


@pytest.mark.asyncio
async def test_run_segment_a_execution_and_staging(caplog):
    """Verify end-to-end execution flow of run_segment_a with mocked DB and pipeline state."""
    caplog.set_level("INFO", logger="knowledge_base.orchestrator.segments")
    sample_plan = RunPlan(
        mode="fresh",
        new_tables=["users", "orders"],
        snapshot={
            "tables": {
                "users": {"columns": [{"name": "id", "type": "INT"}]},
                "orders": {"columns": [{"name": "user_id", "type": "INT"}, {"name": "cust_id", "type": "INT"}]},
            }
        }
    )

    mock_state = {
        "tables": [
            {
                "table_name": "users",
                "table_type": "dimensional",
                "structureddata": {
                    "tablename": "users",
                    "annotations": {"businesspurpose": "Stores user profiles"}
                }
            },
            {
                "table_name": "orders",
                "table_type": "transactional",
                "structureddata": {
                    "tablename": "orders",
                    "annotations": {"businesspurpose": "Stores purchase orders"}
                }
            }
        ],
        "columns": [
            {
                "table": "users",
                "column": "id",
                "datatype": "INT",
                "is_primary": True,
                "embeddingtext": "Column users.id (INT)"
            },
            {
                "table": "orders",
                "column": "user_id",
                "datatype": "INT",
                "is_primary": False,
                "embeddingtext": "Column orders.user_id (INT)"
            },
            {
                "table": "orders",
                "column": "cust_id",
                "datatype": "INT",
                "is_primary": False,
                "embeddingtext": "Column orders.cust_id (INT)"
            }
        ],
        "relationships": [
            {
                "left_table": "orders",
                "left_column": "user_id",
                "right_table": "users",
                "right_column": "id",
                "edge_type": "INFERRED",
                "confidence": 0.9,
                "reason": "Matches PK/FK pattern"
            }
        ],
        "join_clarification_queue": [
            JoinQuestion(
                question_id="jq_1",
                left_table="orders",
                left_column="cust_id",
                candidate_targets=[
                    JoinCandidate(
                        right_table="users",
                        right_column="id",
                        confidence=0.55,
                        reason="Uncertain join due to column name mismatch"
                    )
                ]
            )
        ]
    }

    mock_compiled_pipeline = AsyncMock()
    mock_compiled_pipeline.ainvoke = AsyncMock(return_value=mock_state)

    mock_session = AsyncMock()
    mock_session.execute = AsyncMock()
    mock_session.commit = AsyncMock()
    mock_session.add = MagicMock()
    mock_nested = AsyncMock()
    mock_session.begin_nested = MagicMock(return_value=mock_nested)

    mock_scalar_res = MagicMock()
    mock_scalar_res.scalars.return_value.all.return_value = []
    mock_scalar_res.scalar_one_or_none.return_value = None
    mock_scalar_res.rowcount = 1
    mock_session.execute.return_value = mock_scalar_res
    source_executor = MagicMock()
    source_executor.execute_query_async = AsyncMock(side_effect=lambda sql: (
        [{"__row_count": 1}]
        if "COUNT" in sql.upper()
        else [{"id": 1, "user_id": 1, "cust_id": 1}]
    ))

    with patch("knowledge_base.orchestrator.langgraph_pipeline.build_segment_a_pipeline", return_value=mock_compiled_pipeline):
        with patch("config.database.db_manager.SessionLocal") as mock_session_factory:
            mock_session_factory.return_value.__aenter__.return_value = mock_session

            res: SegmentResult = await run_segment_a(
                run_id="run_12345",
                company_code="TEST_COMP",
                connection_id=1,
                user_id=42,
                plan=sample_plan,
                ddl="CREATE TABLE users (id INT); CREATE TABLE orders (id INT, user_id INT, cust_id INT);",
                db_engine=source_executor,
            )

            assert isinstance(res, SegmentResult)
            assert res.status == "waiting_for_input"
            assert res.next_gate == "join_clarification"
            assert res.gate_has_items is True
            assert res.error is None

            added_objects = [call[0][0] for call in mock_session.add.call_args_list]
            for call in mock_session.add_all.call_args_list:
                added_objects.extend(call[0][0])

            # Verify entities, relationships, and artifact objects were added via db.add
            table_entities = [o for o in added_objects if getattr(o, "__tablename__", "") == "kb_knowledge_entities" and getattr(o, "entity_type", "") == "table"]
            col_entities = [o for o in added_objects if getattr(o, "__tablename__", "") == "kb_knowledge_entities" and getattr(o, "entity_type", "") == "column"]
            rel_entities = [o for o in added_objects if getattr(o, "__tablename__", "") == "kb_knowledge_relationships"]
            artifacts = [o for o in added_objects if getattr(o, "__tablename__", "") == "kb_pipeline_artifacts"]

            assert len(table_entities) == 2
            assert len(col_entities) == 3
            assert len(rel_entities) == 2
            assert len(artifacts) == 1

            # Verify questions were persisted via persist_join_questions (db.execute)
            assert mock_session.execute.called
            stage2_messages = [record.getMessage() for record in caplog.records if "[STAGE2]" in record.getMessage()]
            assert any("technical profiling start" in message for message in stage2_messages)
            assert any("profiling complete" in message for message in stage2_messages)
            assert any("relationship evidence" in message for message in stage2_messages)
            assert any("discovery summary" in message for message in stage2_messages)
            assert any("readiness passed" in message for message in stage2_messages)

            # Check artifact
            art = artifacts[0]
            assert art.run_id == "run_12345"
            assert art.pipeline_status == "waiting_for_input"
            assert art.current_gate == "join_clarification"


@pytest.mark.asyncio
async def test_run_segment_a_merges_rich_annotations_into_entity_proposals():
    """Verify that Segment A merges rich Agent 1 & Agent 2C annotations into staged entity proposals."""
    sample_plan = RunPlan(
        mode="fresh",
        new_tables=["users"],
        snapshot={}
    )

    mock_state = {
        "tables": [
            {
                "table_name": "users",
                "table_type": "dimensional",
                "structureddata": {"tablename": "users"}
            }
        ],
        "columns": [
            {
                "table": "users",
                "column": "id",
                "datatype": "INT",
                "is_primary": True,
            }
        ],
        "table_annotations": [
            {
                "type": "table",
                "sourceagent": "agent1",
                "structureddata": {
                    "tablename": "users",
                    "semanticname": "User Account Profile",
                    "business_purpose": "Stores customer profile metadata",
                },
                "embeddingtext": "Table users contains user profiles, registration details, and security roles.",
                "confidence": 0.95,
                "llm_enriched": True,
            }
        ],
        "column_annotations": [
            {
                "type": "column",
                "sourceagent": "agent2",
                "structureddata": {
                    "table": "users",
                    "column": "id",
                    "semanticlabel": "User Unique ID",
                    "business_purpose": "Unique identifier for user profile",
                },
                "embeddingtext": "Column users.id is the primary surrogate key identifying individual user accounts.",
                "confidence": 0.98,
                "fallbackused": False,
            }
        ],
        "relationships": [],
        "join_clarification_queue": [],
    }

    mock_compiled_pipeline = AsyncMock()
    mock_compiled_pipeline.ainvoke = AsyncMock(return_value=mock_state)

    mock_session = AsyncMock()
    mock_session.execute = AsyncMock()
    mock_session.commit = AsyncMock()
    mock_session.add = MagicMock()
    mock_nested = AsyncMock()
    mock_session.begin_nested = MagicMock(return_value=mock_nested)

    mock_scalar_res = MagicMock()
    mock_scalar_res.scalars.return_value.all.return_value = []
    mock_scalar_res.scalar_one_or_none.return_value = None
    mock_scalar_res.rowcount = 1
    mock_session.execute.return_value = mock_scalar_res

    captured_proposals = []

    async def mock_bulk_upsert(db, company_code, connection_id, run_id, proposals, batch_size=500, **kwargs):
        nonlocal captured_proposals
        captured_proposals = proposals
        return []

    with patch("knowledge_base.orchestrator.langgraph_pipeline.build_segment_a_pipeline", return_value=mock_compiled_pipeline):
        with patch("config.database.db_manager.SessionLocal") as mock_session_factory:
            mock_session_factory.return_value.__aenter__.return_value = mock_session
            with patch("knowledge_base.governance.staging_service.bulk_upsert_entity_proposals", side_effect=mock_bulk_upsert):
                with patch("knowledge_base.governance.run_service.transition", return_value=True):
                    res: SegmentResult = await run_segment_a(
                        run_id="run_rich_123",
                        company_code="TEST_COMP",
                        connection_id=1,
                        user_id=42,
                        plan=sample_plan,
                        ddl="CREATE TABLE users (id INT);"
                    )

                    assert len(captured_proposals) == 2

                    tbl_prop = next(p for p in captured_proposals if p["entity_type"] == "table")
                    col_prop = next(p for p in captured_proposals if p["entity_type"] == "column")

                    # Pre-Gate-1 AI prose is evidence only; Stage 4 regenerates it.
                    assert "ai_description" not in tbl_prop
                    assert tbl_prop["evidence_json"]["legacy_pre_gate_ai_description"] == "Table users contains user profiles, registration details, and security roles."
                    assert tbl_prop["business_name"] == "User Account Profile"
                    assert tbl_prop["evidence_json"]["semantic_annotation"]["sourceagent"] == "agent1"

                    assert "ai_description" not in col_prop
                    assert col_prop["evidence_json"]["legacy_pre_gate_ai_description"] == "Column users.id is the primary surrogate key identifying individual user accounts."
                    assert col_prop["business_name"] == "User Unique ID"
                    assert col_prop["evidence_json"]["semantic_annotation"]["sourceagent"] == "agent2"


if __name__ == "__main__":
    pytest.main([__file__, "-v", "-s"])
