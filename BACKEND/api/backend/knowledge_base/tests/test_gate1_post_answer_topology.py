"""
Unit tests for Task 11: Re-evaluate Topology & Relational Candidates After Gate 1 Answers.
"""

import json
import pytest
from unittest.mock import AsyncMock, patch, MagicMock
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from models import (
    Base,
    KBPipelineRun,
    KBKnowledgeRelationship,
    KBKnowledgeEntity,
    KBKnowledgeRule,
)
from knowledge_base.governance.dependency_graph import load_dependency_graph
from knowledge_base.governance.constants import ApprovalStatus, GovernanceState, WorkflowState
from knowledge_base.governance.utils import utcnow
from knowledge_base.governance.staging_service import list_b1_relationships


class MockAsyncSession:
    def __init__(self, sync_session):
        self.sync = sync_session

    async def execute(self, statement, *args, **kwargs):
        return self.sync.execute(statement, *args, **kwargs)

    async def flush(self):
        self.sync.flush()

    async def commit(self):
        self.sync.commit()

    def add(self, instance):
        self.sync.add(instance)

    def add_all(self, instances):
        self.sync.add_all(instances)


@pytest.fixture
def db_session():
    engine = create_engine("sqlite:///:memory:", echo=False)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    session = Session()
    mock_async = MockAsyncSession(session)
    yield mock_async
    session.close()


@pytest.mark.asyncio
async def test_load_dependency_graph_filters_rejected_relationships(db_session):
    company_code = "COMP01"
    connection_id = 1
    run_id = "run_gate1_topo"

    # Add active relationship
    rel_active = KBKnowledgeRelationship(
        id=101,
        company_code=company_code,
        connection_id=connection_id,
        run_id=run_id,
        record_key="rel:orders:customers",
        left_table="orders",
        left_column="customer_id",
        right_table="customers",
        right_column="id",
        relationship_type="USER_CONFIRMED",
        approval_status=ApprovalStatus.PENDING_REVIEW.value,
        governance_state=GovernanceState.PENDING_APPROVAL.value,
        is_current=0,
        updated_at=utcnow(),
    )
    # Add rejected relationship
    rel_rejected = KBKnowledgeRelationship(
        id=102,
        company_code=company_code,
        connection_id=connection_id,
        run_id=run_id,
        record_key="rel:orders:products",
        left_table="orders",
        left_column="product_id",
        right_table="products",
        right_column="id",
        relationship_type="NOT_A_JOIN",
        approval_status=ApprovalStatus.REJECTED.value,
        governance_state=GovernanceState.REJECTED.value,
        is_current=0,
        updated_at=utcnow(),
    )
    db_session.add_all([rel_active, rel_rejected])
    await db_session.commit()

    graph = await load_dependency_graph(
        db_session,
        company_code=company_code,
        connection_id=connection_id,
        run_id=run_id,
    )

    # Active rel should have forward edges from entities
    assert "rel:orders:customers" in graph.forward.get("entity:table:orders", set())
    assert "rel:orders:customers" in graph.forward.get("entity:table:customers", set())

    # Rejected rel should NOT have forward edges
    assert "rel:orders:products" not in graph.forward.get("entity:table:orders", set())
    assert "rel:orders:products" not in graph.forward.get("entity:table:products", set())


@pytest.mark.asyncio
async def test_list_b1_relationships_enforces_flags_and_gate1_approval(db_session):
    base = {
        "company_code": "COMP01",
        "connection_id": 1,
        "run_id": "run_b1_flags",
        "approval_status": ApprovalStatus.PENDING_REVIEW.value,
        "governance_state": GovernanceState.PENDING_APPROVAL.value,
    }
    valid = KBKnowledgeRelationship(
        **base, id=301, record_key="rel:valid", left_table="orders", left_column="customer_id",
        right_table="customers", right_column="id", relationship_type="INFERRED",
        validation_json=json.dumps({"flags": {
            "structural_valid": True, "semantic_valid": True,
            "approved": False, "sql_safe": False,
        }}),
    )
    unsafe = KBKnowledgeRelationship(
        **base, id=302, record_key="rel:unsafe", left_table="orders", left_column="label",
        right_table="customers", right_column="id", relationship_type="INFERRED",
        validation_json=json.dumps({"flags": {
            "structural_valid": True, "semantic_valid": False,
            "approved": False, "sql_safe": False,
        }}),
    )
    unapproved_gate1 = KBKnowledgeRelationship(
        **base, id=303, record_key="rel:gate1", left_table="orders", left_column="customer_id",
        right_table="customers", right_column="id", relationship_type="USER_CONFIRMED",
        validation_json=json.dumps({"flags": {
            "structural_valid": True, "semantic_valid": True,
            "approved": False, "sql_safe": False,
        }}),
    )
    missing_flags = KBKnowledgeRelationship(
        **base, id=304, record_key="rel:missing-flags", left_table="orders", left_column="customer_id",
        right_table="customers", right_column="id", relationship_type="INFERRED",
        validation_json=json.dumps({"status": "accepted"}),
    )
    db_session.add_all([valid, unsafe, unapproved_gate1, missing_flags])
    await db_session.commit()

    relationships = await list_b1_relationships(
        db_session, company_code="COMP01", connection_id=1, run_id="run_b1_flags"
    )

    assert [relationship.record_key for relationship in relationships] == ["rel:valid"]


@pytest.mark.asyncio
async def test_run_segment_b1_initial_state_post_gate1_topology(db_session):
    company_code = "COMP01"
    connection_id = 1
    run_id = "run_b1_gate1_test"

    run = KBPipelineRun(
        id=1,
        company_code=company_code,
        connection_id=connection_id,
        run_id=run_id,
        created_by=10,
        workflow_state=WorkflowState.JOIN_CLARIFICATION.value,
        schema_fingerprint="fp123",
        document_manifest_json="{}",
        schema_snapshot_json=json.dumps({
            "tables": {
                "orders": {"columns": {"id": {"data_type": "INT"}, "customer_id": {"data_type": "INT"}}},
                "customers": {"columns": {"id": {"data_type": "INT"}, "name": {"data_type": "VARCHAR"}}},
                "products": {"columns": {"id": {"data_type": "INT"}, "title": {"data_type": "VARCHAR"}}},
            }
        }),
        created_at=utcnow(),
    )
    rel1 = KBKnowledgeRelationship(
        id=201,
        company_code=company_code,
        connection_id=connection_id,
        run_id=run_id,
        record_key="rel:orders:customers",
        left_table="orders",
        left_column="customer_id",
        right_table="customers",
        right_column="id",
        relationship_type="USER_CONFIRMED",
        approval_status=ApprovalStatus.PENDING_REVIEW.value,
        governance_state=GovernanceState.PENDING_APPROVAL.value,
        validation_json=json.dumps({"flags": {
            "structural_valid": True,
            "semantic_valid": True,
            "approved": True,
            "sql_safe": True,
        }}),
        is_current=0,
        updated_at=utcnow(),
    )
    db_session.add_all([run, rel1])
    await db_session.commit()

    captured_initial_state = {}

    async def mock_ainvoke(initial_state):
        nonlocal captured_initial_state
        captured_initial_state = dict(initial_state)
        return {
            "metrics": [],
            "kpis": [],
            "constraints": [],
            "derivedlogic": [],
            "businessrules": [],
            "rolemappings": [],
            "flows": [],
        }

    mock_pipeline = MagicMock()
    mock_pipeline.ainvoke = AsyncMock(side_effect=mock_ainvoke)

    with patch("knowledge_base.governance.run_service.load_scoped_run", AsyncMock(return_value=run)), \
         patch("knowledge_base.orchestrator.segments._resolve_ddl_and_sop", AsyncMock(return_value=("CREATE TABLE orders (id INT);", ""))), \
         patch("services.agent_connection_utils.build_db_executor", AsyncMock(return_value=None)), \
         patch("knowledge_base.orchestrator.segments.db_manager") as mock_db_mgr, \
         patch("knowledge_base.orchestrator.langgraph_pipeline.build_segment_b1_pipeline", return_value=mock_pipeline):

        mock_db_mgr.SessionLocal.return_value.__aenter__.return_value = db_session

        from knowledge_base.orchestrator.segments import run_segment_b1
        await run_segment_b1(
            run_id=run_id,
            company_code=company_code,
            connection_id=connection_id,
            user_id=10,
        )

    assert "relationships_all" in captured_initial_state
    assert len(captured_initial_state["relationships_all"]) == 1
    assert captured_initial_state["relationships_all"][0]["left_table"] == "orders"

    assert {table["table_name"] for table in captured_initial_state["tables"]} == {
        "orders",
        "customers",
        "products",
    }
    assert captured_initial_state["parsed_tables"] == captured_initial_state["tables"]

    assert "dependency_graph" in captured_initial_state
    dep_graph = captured_initial_state["dependency_graph"]
    assert "rel:orders:customers" in dep_graph.forward.get("entity:table:orders", set())

    assert "orphan_tables" in captured_initial_state
    assert "products" in captured_initial_state["orphan_tables"]
    assert "orders" not in captured_initial_state["orphan_tables"]
    assert "customers" not in captured_initial_state["orphan_tables"]

    assert "coverage_report" in captured_initial_state
    cov = captured_initial_state["coverage_report"]
    assert cov["total_tables"] == 3
    assert cov["tables_with_relations"] == 2
    assert cov["orphan_count"] == 1
