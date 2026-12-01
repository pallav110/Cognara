"""
Unit tests for knowledge_base/governance/dependency_graph.py.
"""

import json
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from models import (
    Base,
    KBHitlQueue,
    KBKnowledgeEntity,
    KBKnowledgeRelationship,
    KBKnowledgeRule,
)
from knowledge_base.governance.dependency_graph import (
    DependencyGraph,
    affected_records,
    get_changed_keys_from_answered_queue,
    load_dependency_graph,
)
from knowledge_base.governance.utils import utcnow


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


def test_dependency_graph_add_edge_and_edges():
    graph = DependencyGraph()
    graph.add_edge("entity:column:orders:total_amount", "rule:metric:total_sales")

    assert "entity:column:orders:total_amount" in graph.forward
    assert "rule:metric:total_sales" in graph.forward["entity:column:orders:total_amount"]

    assert "rule:metric:total_sales" in graph.reverse
    assert "entity:column:orders:total_amount" in graph.reverse["rule:metric:total_sales"]


def test_descendants_empty_and_unknown():
    graph = DependencyGraph()
    assert graph.descendants(set()) == set()
    assert graph.descendants({"unknown:key"}) == {"unknown:key"}


def test_descendants_direct_and_transitive():
    graph = DependencyGraph()
    graph.add_edge("entity:column:orders:qty", "rule:metric:total_qty")
    graph.add_edge("rule:metric:total_qty", "rule:kpi:target_qty")

    desc = graph.descendants({"entity:column:orders:qty"})
    assert desc == {
        "entity:column:orders:qty",
        "rule:metric:total_qty",
        "rule:kpi:target_qty",
    }

    desc_metric = graph.descendants({"rule:metric:total_qty"})
    assert desc_metric == {"rule:metric:total_qty", "rule:kpi:target_qty"}


def test_descendants_multiple_rules_sharing_dependency():
    graph = DependencyGraph()
    graph.add_edge("entity:column:orders:price", "rule:metric:avg_price")
    graph.add_edge("entity:column:orders:price", "rule:metric:max_price")

    desc = graph.descendants({"entity:column:orders:price"})
    assert desc == {
        "entity:column:orders:price",
        "rule:metric:avg_price",
        "rule:metric:max_price",
    }


def test_descendants_cyclic_graph():
    graph = DependencyGraph()
    graph.add_edge("node_a", "node_b")
    graph.add_edge("node_b", "node_c")
    graph.add_edge("node_c", "node_a")

    desc = graph.descendants({"node_a"})
    assert desc == {"node_a", "node_b", "node_c"}


@pytest.mark.asyncio
async def test_get_changed_keys_from_answered_queue(db_session):
    q1 = KBHitlQueue(
        id=1,
        company_code="TEST",
        connection_id=1,
        run_id="run-1",
        gate="semantic_clarification",
        round=1,
        question_id="q1",
        question_type="join",
        subject_key="rule:metric:total_sales",
        payload_json="{}",
        status="answered",
        answered_at=utcnow(),
    )
    q2 = KBHitlQueue(
        id=2,
        company_code="TEST",
        connection_id=1,
        run_id="run-1",
        gate="semantic_clarification",
        round=1,
        question_id="q2",
        question_type="join",
        subject_key="relationship:orders:cust",
        payload_json="{}",
        status="pending",
        answered_at=None,  # Not answered
    )
    db_session.add_all([q1, q2])
    await db_session.flush()

    keys = await get_changed_keys_from_answered_queue(
        db_session,
        company_code="TEST",
        connection_id=1,
        run_id="run-1",
        round=1,
    )
    assert keys == {"rule:metric:total_sales"}


@pytest.mark.asyncio
async def test_load_dependency_graph_and_affected_records(db_session):
    company_code = "TEST"
    connection_id = 1
    run_id = "run-123"

    # Entities
    ent_table = KBKnowledgeEntity(
        id=10,
        company_code=company_code,
        connection_id=connection_id,
        run_id=run_id,
        record_key="entity:table:orders",
        entity_type="table",
        table_name="orders",
    )
    ent_col = KBKnowledgeEntity(
        id=11,
        company_code=company_code,
        connection_id=connection_id,
        run_id=run_id,
        record_key="entity:column:orders:amount",
        entity_type="column",
        table_name="orders",
        column_name="amount",
    )

    # Relationships
    rel = KBKnowledgeRelationship(
        id=20,
        company_code=company_code,
        connection_id=connection_id,
        run_id=run_id,
        record_key="relationship:orders:customer_id:customers:id",
        left_table="orders",
        left_column="customer_id",
        right_table="customers",
        right_column="id",
    )

    # Rules
    rule1 = KBKnowledgeRule(
        id=30,
        company_code=company_code,
        connection_id=connection_id,
        run_id=run_id,
        record_key="rule:metric:total_revenue",
        rule_type="metric",
        rule_name="total_revenue",
        target_table="orders",
        target_column="amount",
        dependency_keys_json=json.dumps(["entity:column:orders:amount"]),
    )
    rule2 = KBKnowledgeRule(
        id=31,
        company_code=company_code,
        connection_id=connection_id,
        run_id=run_id,
        record_key="rule:kpi:revenue_target",
        rule_type="kpi",
        rule_name="revenue_target",
        dependency_keys_json=json.dumps(["rule:metric:total_revenue"]),
    )

    db_session.add_all([ent_table, ent_col, rel, rule1, rule2])
    await db_session.flush()

    graph = await load_dependency_graph(
        db_session,
        company_code=company_code,
        connection_id=connection_id,
        run_id=run_id,
    )

    assert "entity:column:orders:amount" in graph.forward
    assert "rule:metric:total_revenue" in graph.forward["entity:column:orders:amount"]
    assert "rule:kpi:revenue_target" in graph.forward["rule:metric:total_revenue"]

    # Test affected_records with explicit changed key
    affected = await affected_records(
        db_session,
        company_code=company_code,
        connection_id=connection_id,
        run_id=run_id,
        changed_keys={"entity:column:orders:amount"},
    )
    assert affected == {
        "entity:column:orders:amount",
        "rule:metric:total_revenue",
        "rule:kpi:revenue_target",
    }


@pytest.mark.asyncio
async def test_load_dependency_graph_filters_unapproved_is_current_rows(db_session):
    company_code = "TEST"
    connection_id = 1
    run_id_current = "run-active"
    run_id_other = "run-old"

    # 1. Approved prior current rule -> should be included
    approved_rule = KBKnowledgeRule(
        id=101,
        company_code=company_code,
        connection_id=connection_id,
        run_id=run_id_other,
        record_key="rule:metric:approved_prior",
        rule_type="metric",
        rule_name="approved_prior",
        target_table="orders",
        target_column="amount",
        is_current=1,
        approval_status="approved",
        governance_state="approved",
        dependency_keys_json=json.dumps(["entity:column:orders:amount"]),
    )

    # 2. Unapproved prior current rule (e.g. pending_approval) -> should be IGNORED
    unapproved_rule = KBKnowledgeRule(
        id=102,
        company_code=company_code,
        connection_id=connection_id,
        run_id=run_id_other,
        record_key="rule:metric:unapproved_prior",
        rule_type="metric",
        rule_name="unapproved_prior",
        target_table="orders",
        target_column="amount",
        is_current=1,
        approval_status="pending",
        governance_state="pending_approval",
        dependency_keys_json=json.dumps(["entity:column:orders:amount"]),
    )

    db_session.add_all([approved_rule, unapproved_rule])
    await db_session.flush()

    graph = await load_dependency_graph(
        db_session,
        company_code=company_code,
        connection_id=connection_id,
        run_id=run_id_current,
    )

    deps = graph.forward.get("entity:column:orders:amount", set())
    assert "rule:metric:approved_prior" in deps
    assert "rule:metric:unapproved_prior" not in deps
