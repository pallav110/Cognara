"""
Unit tests for Task 4: Segment C Publication Service & Orchestration.

Tests:
1. promote_run promotes approved staged rows to is_current = 1, governance_state = approved.
2. Demotes prior current rows to is_current = 0, approval_status = stale.
3. Leaves rejected staged rows with is_current = 0 and enqueues no upsert vectors.
4. Enqueues vector outbox entries for promoted rows (upsert) and stale rows (delete).
5. Deterministic graph projection & checksum.
6. Safe idempotency on re-running completed runs.
7. Blocking on pending_clarification or unreviewed items.
"""

import json

import pytest
from unittest.mock import AsyncMock, patch
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker

from models import (
    Base,
    KBPipelineArtifact,
    KBPipelineRun,
    KBPipelineState,
    KBKnowledgeClaim,
    KBKnowledgeEntity,
    KBKnowledgeRelationship,
    KBKnowledgeRule,
    KBVectorOutbox,
    KBVectorIndexRun,
)
from knowledge_base.governance.constants import (
    ApprovalStatus,
    GovernanceState,
    VectorOutboxStatus,
    WorkflowState,
)
from knowledge_base.governance.publication_service import (
    PublicationConflictError,
    PublicationError,
    build_graph_projection,
    enqueue_vector_outbox_for_promoted_rows,
    promote_run,
    _generate_vector_payload,
)
from knowledge_base.orchestrator.governed_jobs import run_segment_c_job


_pk_counter = 7000

def _register_auto_id_listeners():
    models = [KBKnowledgeClaim, KBVectorOutbox, KBKnowledgeEntity, KBKnowledgeRelationship, KBKnowledgeRule, KBPipelineRun, KBPipelineArtifact, KBVectorIndexRun]
    for model in models:
        @event.listens_for(model, "before_insert")
        def _auto_id(mapper, connection, target):
            global _pk_counter
            if getattr(target, "id", None) is None:
                _pk_counter += 1
                target.id = _pk_counter

_register_auto_id_listeners()


def test_metric_vector_payload_keeps_authoritative_binding_fields():
    metric = KBKnowledgeRule(
        company_code="comp_pub",
        connection_id=201,
        run_id="run_metric",
        record_key="rule:metric:revenue",
        rule_type="metric",
        rule_name="revenue",
        target_table="order_payments",
        target_column="payment_value",
        formula_sql="SUM(order_payments.payment_value)",
        aggregation="SUM",
        approval_status=ApprovalStatus.APPROVED.value,
        governance_state=GovernanceState.APPROVED.value,
        is_current=1,
    )

    _, payload = _generate_vector_payload(
        metric,
        company_code="comp_pub",
        connection_id=201,
        run_id="run_metric",
        operation="upsert",
    )

    structured = payload["structureddata"]
    assert structured["metric_name"] == "revenue"
    assert structured["table"] == "order_payments"
    assert structured["column"] == "payment_value"
    assert structured["aggregation"] == "SUM"
    assert structured["bound"] is True


class MockAsyncSession:
    def __init__(self, sync_session):
        self.sync = sync_session

    async def execute(self, statement, *args, **kwargs):
        return self.sync.execute(statement, *args, **kwargs)

    async def flush(self):
        self.sync.flush()

    async def commit(self):
        self.sync.commit()

    async def rollback(self):
        self.sync.rollback()

    async def refresh(self, instance):
        self.sync.refresh(instance)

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


def _create_test_run(
    *,
    id: int = 1,
    company_code: str = "comp_pub",
    connection_id: int = 201,
    run_id: str = "run_pub_100",
    workflow_state: str = WorkflowState.PUBLISHING.value,
) -> KBPipelineRun:
    return KBPipelineRun(
        id=id,
        run_id=run_id,
        company_code=company_code,
        connection_id=connection_id,
        workflow_state=workflow_state,
        current_gate=None,
        current_round=1,
        schema_fingerprint="fp_pub123",
        schema_snapshot_json='{"tables": {"orders": {"table_name": "orders"}, "customers": {"table_name": "customers"}}}',
        document_manifest_json="[]",
        plan_json='{"mode": "fresh"}',
    )


@pytest.mark.asyncio
async def test_promote_run_success(db_session):
    run = _create_test_run()
    db_session.add(run)

    # 1. Existing current relationship (v1)
    old_rel = KBKnowledgeRelationship(
        id=10,
        company_code="comp_pub",
        connection_id=201,
        run_id="run_old_001",
        record_key="rel:orders:customer_id:customers:id",
        left_table="orders",
        left_column="customer_id",
        right_table="customers",
        right_column="id",
        relationship_type="MANY_TO_ONE",
        approval_status=ApprovalStatus.APPROVED.value,
        governance_state=GovernanceState.APPROVED.value,
        is_current=1,
        version=1,
    )
    db_session.add(old_rel)

    # 2. Staged approved entity
    staged_ent = KBKnowledgeEntity(
        id=20,
        company_code="comp_pub",
        connection_id=201,
        run_id="run_pub_100",
        record_key="entity:table:orders",
        entity_type="table",
        table_name="orders",
        approval_status=ApprovalStatus.APPROVED.value,
        governance_state=GovernanceState.APPROVED.value,
        is_current=0,
        version=1,
    )
    db_session.add(staged_ent)

    # 3. Staged approved relationship (v1 staged -> should become v2 on promote)
    staged_rel = KBKnowledgeRelationship(
        id=21,
        company_code="comp_pub",
        connection_id=201,
        run_id="run_pub_100",
        record_key="rel:orders:customer_id:customers:id",
        left_table="orders",
        left_column="customer_id",
        right_table="customers",
        right_column="id",
        relationship_type="MANY_TO_ONE",
        confidence_score=0.95,
        approval_status=ApprovalStatus.APPROVED.value,
        governance_state=GovernanceState.APPROVED.value,
        is_current=0,
        version=1,
    )
    db_session.add(staged_rel)

    # 4. Staged rejected rule
    staged_rule = KBKnowledgeRule(
        id=22,
        company_code="comp_pub",
        connection_id=201,
        run_id="run_pub_100",
        record_key="rule:metric:bad_metric",
        rule_type="metric",
        rule_name="bad_metric",
        approval_status=ApprovalStatus.REJECTED.value,
        governance_state=GovernanceState.REJECTED.value,
        is_current=0,
        version=1,
    )
    db_session.add(staged_rule)

    # Defense in depth: an approved flag cannot promote a rule without an
    # explicit accepted validation result.
    unvalidated_rule = KBKnowledgeRule(
        id=23,
        company_code="comp_pub",
        connection_id=201,
        run_id="run_pub_100",
        record_key="rule:flow_state:unsafe_lifecycle",
        rule_type="flow_state",
        rule_name="unsafe_lifecycle",
        validation_json=None,
        approval_status=ApprovalStatus.APPROVED.value,
        governance_state=GovernanceState.APPROVED.value,
        is_current=0,
        version=1,
    )
    db_session.add(unvalidated_rule)
    await db_session.flush()

    # Act
    res = await promote_run(
        db_session,
        company_code="comp_pub",
        connection_id=201,
        run_id="run_pub_100",
        actor_id=99,
    )

    # Assert
    assert res.status == "success"
    assert res.promoted_count == 2
    assert res.stale_count == 1
    assert res.rejected_count == 1
    assert res.outbox_count == 3  # 2 upserts (entity, rel) + 1 delete (old_rel)
    assert res.graph_version.startswith("g_run_pub_100_")

    # Verify old_rel demoted to stale
    assert old_rel.is_current == 0
    assert old_rel.approval_status == ApprovalStatus.STALE.value

    # Verify staged_rel promoted to current v2
    assert staged_rel.is_current == 1
    assert staged_rel.version == 2

    # Verify staged_ent promoted to current v1
    assert staged_ent.is_current == 1

    # Verify staged_rule remains rejected
    assert staged_rule.is_current == 0
    assert staged_rule.approval_status == ApprovalStatus.REJECTED.value
    assert unvalidated_rule.is_current == 0

    # Verify run transition to COMPLETED
    assert run.workflow_state == WorkflowState.COMPLETED.value
    assert run.graph_version == res.graph_version
    assert run.completed_at is not None

    # Verify artifact saved
    stmt_art = select(KBPipelineArtifact).where(KBPipelineArtifact.run_id == "run_pub_100")
    art_res = await db_session.execute(stmt_art)
    art = art_res.scalar_one()
    assert art.graph_version == res.graph_version
    assert art.pipeline_status == "success"
    assert art.record_count == 2


@pytest.mark.asyncio
async def test_promote_run_blocking_pending_clarification(db_session):
    run = _create_test_run(run_id="run_pub_200")
    db_session.add(run)

    staged_ent = KBKnowledgeEntity(
        id=30,
        company_code="comp_pub",
        connection_id=201,
        run_id="run_pub_200",
        record_key="entity:table:orders",
        entity_type="table",
        table_name="orders",
        approval_status=ApprovalStatus.PENDING_REVIEW.value,
        governance_state=GovernanceState.PENDING_CLARIFICATION.value,
        is_current=0,
        version=1,
    )
    db_session.add(staged_ent)
    await db_session.flush()

    with pytest.raises(PublicationError) as exc_info:
        await promote_run(
            db_session,
            company_code="comp_pub",
            connection_id=201,
            run_id="run_pub_200",
        )
    assert "pending_clarification" in str(exc_info.value)


@pytest.mark.asyncio
async def test_promote_run_blocking_pending_approval(db_session):
    run = _create_test_run(run_id="run_pub_201")
    db_session.add(run)

    staged_ent = KBKnowledgeEntity(
        id=31,
        company_code="comp_pub",
        connection_id=201,
        run_id="run_pub_201",
        record_key="entity:table:unreviewed",
        entity_type="table",
        table_name="unreviewed",
        approval_status=ApprovalStatus.PENDING_REVIEW.value,
        governance_state=GovernanceState.PENDING_APPROVAL.value,
        is_current=0,
        version=1,
    )
    db_session.add(staged_ent)
    await db_session.flush()

    with pytest.raises(PublicationError) as exc_info:
        await promote_run(
            db_session,
            company_code="comp_pub",
            connection_id=201,
            run_id="run_pub_201",
        )
    assert "pending_review" in str(exc_info.value) or "pending" in str(exc_info.value)


@pytest.mark.asyncio
async def test_promote_run_idempotency_already_completed(db_session):
    run = _create_test_run(run_id="run_pub_300", workflow_state=WorkflowState.COMPLETED.value)
    run.graph_version = "g_run_pub_300_abc123"
    db_session.add(run)
    await db_session.flush()

    res = await promote_run(
        db_session,
        company_code="comp_pub",
        connection_id=201,
        run_id="run_pub_300",
    )
    assert res.status == "already_completed"
    assert res.graph_version == "g_run_pub_300_abc123"


@pytest.mark.asyncio
async def test_build_graph_projection_checksum_deterministic(db_session):
    rel1 = KBKnowledgeRelationship(
        id=40,
        company_code="comp_pub",
        connection_id=201,
        run_id="run_pub_400",
        record_key="rel:b_table:col:a_table:col",
        left_table="b_table",
        left_column="col",
        right_table="a_table",
        right_column="col",
        relationship_type="MANY_TO_ONE",
        approval_status=ApprovalStatus.APPROVED.value,
        governance_state=GovernanceState.APPROVED.value,
        is_current=1,
        version=1,
    )
    rel2 = KBKnowledgeRelationship(
        id=41,
        company_code="comp_pub",
        connection_id=201,
        run_id="run_pub_400",
        record_key="rel:a_table:col:c_table:col",
        left_table="a_table",
        left_column="col",
        right_table="c_table",
        right_column="col",
        relationship_type="ONE_TO_MANY",
        approval_status=ApprovalStatus.APPROVED.value,
        governance_state=GovernanceState.APPROVED.value,
        is_current=1,
        version=1,
    )
    db_session.add_all([rel1, rel2])
    await db_session.flush()

    proj1 = await build_graph_projection(
        db_session,
        company_code="comp_pub",
        connection_id=201,
        run_id="run_pub_400",
    )

    proj2 = await build_graph_projection(
        db_session,
        company_code="comp_pub",
        connection_id=201,
        run_id="run_pub_400",
    )

    assert proj1.graph_checksum == proj2.graph_checksum
    assert proj1.graph_version == proj2.graph_version
    assert len(proj1.nodes) == 3
    assert [n["table"] for n in proj1.nodes] == ["a_table", "b_table", "c_table"]


@pytest.mark.asyncio
async def test_enqueue_vector_outbox_idempotency(db_session):
    ent = KBKnowledgeEntity(
        id=50,
        company_code="comp_pub",
        connection_id=201,
        run_id="run_pub_500",
        record_key="entity:table:users",
        entity_type="table",
        table_name="users",
        approval_status=ApprovalStatus.APPROVED.value,
        governance_state=GovernanceState.APPROVED.value,
        is_current=1,
        version=1,
    )

    # First call: should insert 1 row
    c1 = await enqueue_vector_outbox_for_promoted_rows(
        db_session,
        company_code="comp_pub",
        connection_id=201,
        run_id="run_pub_500",
        promoted_rows=[ent],
        stale_rows=[],
    )
    assert c1 == 1

    # Simulate a lost checkpoint while the durable outbox row remains.
    db_session.sync.query(KBVectorIndexRun).filter_by(run_id="run_pub_500").delete()
    await db_session.flush()

    # Retry inserts no duplicate and reconstructs counts from the full outbox.
    c2 = await enqueue_vector_outbox_for_promoted_rows(
        db_session,
        company_code="comp_pub",
        connection_id=201,
        run_id="run_pub_500",
        promoted_rows=[ent],
        stale_rows=[],
    )
    assert c2 == 0
    checkpoint = (
        await db_session.execute(
            select(KBVectorIndexRun).where(KBVectorIndexRun.run_id == "run_pub_500")
        )
    ).scalar_one()
    assert checkpoint.status == "vector_queued"
    assert checkpoint.total_items == 1
    assert checkpoint.queued_items == 1

    c3 = await enqueue_vector_outbox_for_promoted_rows(
        db_session,
        company_code="comp_pub",
        connection_id=201,
        run_id="run_pub_500",
        promoted_rows=[ent],
        stale_rows=[],
    )
    assert c3 == 0
    assert checkpoint.total_items == 1


@pytest.mark.asyncio
async def test_enqueue_vector_outbox_payload_contract(db_session):
    ent = KBKnowledgeEntity(
        id=60,
        company_code="comp_contract",
        connection_id=300,
        run_id="run_pub_contract",
        record_key="entity:table:orders",
        entity_type="table",
        table_name="orders",
        approval_status=ApprovalStatus.APPROVED.value,
        governance_state=GovernanceState.APPROVED.value,
        is_current=1,
        version=2,
    )

    c = await enqueue_vector_outbox_for_promoted_rows(
        db_session,
        company_code="comp_contract",
        connection_id=300,
        run_id="run_pub_contract",
        promoted_rows=[ent],
        stale_rows=[],
        graph_version="g_run_pub_contract_123456",
    )
    assert c == 1

    stmt = select(KBVectorOutbox).where(KBVectorOutbox.run_id == "run_pub_contract")
    res = await db_session.execute(stmt)
    outbox_row = res.scalar_one()

    import json
    payload = json.loads(outbox_row.payload_json)

    # Verify outbox payload contract fields
    assert payload["company_code"] == "comp_contract"
    assert payload["connection_id"] == 300
    assert payload["run_id"] == "run_pub_contract"
    assert payload["collection_name"] == "knowledge_base_comp_contract_300"
    assert payload["point_id"] is not None
    assert len(payload["point_id"]) == 36
    assert payload["graph_version"] == "g_run_pub_contract_123456"
    assert payload["operation"] == "upsert"
    assert payload["record_type"] == "entity"
    assert payload["record_key"] == "entity:table:orders"
    assert payload["record_version"] == 2
    assert "vector_text" in payload
    assert "metadata" in payload
    assert payload["metadata"]["point_id"] == payload["point_id"]


def test_generate_vector_payload_all_record_types():
    from knowledge_base.governance.publication_service import _generate_vector_payload

    # 1. Legacy AI-only prose must not become published authority.
    table_ent = KBKnowledgeEntity(
        record_key="entity:table:orders",
        entity_type="table",
        table_name="orders",
        business_name="Sales Orders",
        ai_description="The Orders table tracks all customer purchases including order status, timestamps, and total amounts.",
        approved_description=None,
        evidence_json=json.dumps({
            "columns": [
                {"name": "id", "type": "INT", "is_primary_key": True},
                {"name": "status", "type": "VARCHAR", "is_primary_key": False},
            ],
            "semantic_attributes": {
                "primarykey": ["id"],
                "pk_source": "ddl",
                "foreignkeys": [],
                "tabletype": "transactional",
                "entitytype": "TransactionTable",
                "iscruft": True,
                "hasstatuscolumn": True,
                "hastimecolumns": False,
                "row_grain": {
                    "kind": "primary_key",
                    "key_columns": ["id"],
                    "source": "ddl",
                    "confidence": 1.0,
                },
            },
        }),
    )
    v_text_t, meta_t = _generate_vector_payload(table_ent, "comp1", 100, "run1", "upsert")
    assert "The Orders table tracks all customer purchases" not in v_text_t
    assert v_text_t.startswith("orders")
    assert "Columns: id (INT), status (VARCHAR)" in v_text_t
    assert meta_t["type"] == "table"
    assert meta_t["status"] == "accepted"
    assert meta_t["confidence"] == 0.25
    assert meta_t["tables"] == ["orders"]
    assert meta_t["columns"] == ["id", "status"]
    assert len(meta_t["column_details"]) == 2
    assert meta_t["column_details"][0]["column_name"] == "id"
    assert meta_t["column_details"][0]["is_primary_key"] is True
    assert meta_t["entity_type"] == "table"
    assert meta_t["table_name"] == "orders"
    assert meta_t["table"] == "orders"
    assert meta_t["business_name"] == "Sales Orders"
    assert meta_t["description_source"] == "physical_name"
    assert meta_t["is_primary_key"] is False
    assert meta_t["is_categorical"] is False
    assert meta_t["structureddata"]["primarykey"] == ["id"]
    assert meta_t["structureddata"]["tabletype"] == "transactional"
    assert meta_t["structureddata"]["entitytype"] == "TransactionTable"
    assert meta_t["structureddata"]["iscruft"] is True
    assert meta_t["structureddata"]["hasstatuscolumn"] is True
    assert meta_t["structureddata"]["row_grain"]["key_columns"] == ["id"]

    # 2. Column entity with categorical values
    col_ent = KBKnowledgeEntity(
        record_key="entity:column:orders:status",
        entity_type="column",
        table_name="orders",
        column_name="status",
        business_name="Order Status",
        ai_description="Represents the lifecycle state of a customer order.",
        approved_description=None,
        data_type="VARCHAR",
        is_primary_key=0,
        is_categorical=1,
        is_sensitive=0,
        categorical_values='["pending", "shipped", "delivered", "cancelled"]',
    )
    v_text_c, meta_c = _generate_vector_payload(col_ent, "comp1", 100, "run1", "upsert")
    assert "Represents the lifecycle state of a customer order." not in v_text_c
    assert v_text_c.startswith("orders.status")
    assert "[Categorical values: pending, shipped, delivered, cancelled]" in v_text_c
    assert meta_c["type"] == "column"
    assert meta_c["status"] == "accepted"
    assert meta_c["confidence"] == 0.25
    assert meta_c["tables"] == ["orders"]
    assert meta_c["columns"] == ["status"]
    assert meta_c["entity_type"] == "column"
    assert meta_c["table_name"] == "orders"
    assert meta_c["table"] == "orders"
    assert meta_c["column_name"] == "status"
    assert meta_c["column"] == "status"
    assert meta_c["data_type"] == "VARCHAR"
    assert meta_c["is_primary_key"] is False
    assert meta_c["is_categorical"] is True
    assert meta_c["is_sensitive"] is False
    assert meta_c["business_name"] == "Order Status"
    assert meta_c["business_purpose"] == "orders.status"
    assert meta_c["structureddata"]["business_purpose"] == "orders.status"

    # Governed Agent 2 semantics must survive relational staging and publication.
    semantic_col = KBKnowledgeEntity(
        record_key="entity:column:orders:ordered_at",
        entity_type="column",
        table_name="orders",
        column_name="ordered_at",
        business_name="Order timestamp",
        approved_description="When the order was placed.",
        data_type="timestamp",
        evidence_json=json.dumps({
            "semantic_attributes": {
                "role": "temporal",
                "semantic_roles": ["temporal"],
                "aggregation": "NONE",
                "nullhandling": "STRICT",
                "nullable": False,
                "annotations": {
                    "semanticlabel": "order placed at",
                    "currencylike": False,
                },
            }
        }),
    )
    _, semantic_meta = _generate_vector_payload(
        semantic_col, "comp1", 100, "run1", "upsert"
    )
    structured = semantic_meta["structureddata"]
    assert structured["role"] == "temporal"
    assert structured["semantic_roles"] == ["temporal"]
    assert structured["aggregation"] == "NONE"
    assert structured["nullhandling"] == "STRICT"
    assert structured["nullable"] is False
    assert structured["annotations"]["semanticlabel"] == "order placed at"

    # 3. Relationship
    rel_ent = KBKnowledgeRelationship(
        record_key="rel:orders:customer_id:customers:id",
        left_table="orders",
        left_column="customer_id",
        right_table="customers",
        right_column="id",
        relationship_type="MANY_TO_ONE",
        join_type="INNER",
        confidence_score=0.95,
        reason="FK constraint from orders to customers",
    )
    v_text_r, meta_r = _generate_vector_payload(rel_ent, "comp1", 100, "run1", "upsert")
    assert "orders.customer_id MANY_TO_ONE customers.id" in v_text_r
    assert meta_r["type"] == "join"
    assert meta_r["status"] == "accepted"
    assert meta_r["confidence"] == 0.95
    assert meta_r["tables"] == ["orders", "customers"]
    assert meta_r["columns"] == ["customer_id", "id"]
    assert meta_r["left_table"] == "orders"
    assert meta_r["right_table"] == "customers"
    assert meta_r["join_type"] == "INNER"

    # 4. Metric Rule with enriched embeddingtext in evidence_json
    metric_rule_enriched = KBKnowledgeRule(
        record_key="rule:metric:total_revenue",
        rule_type="metric",
        rule_name="total_revenue",
        description="Total revenue from all completed orders",
        target_table="orders",
        target_column="total_amount",
        formula_sql="SUM(total_amount)",
        evidence_json='{"embeddingtext": "Total revenue represents gross income generated from fulfilled customer orders across all active sales channels."}',
    )
    v_text_me, meta_me = _generate_vector_payload(metric_rule_enriched, "comp1", 100, "run1", "upsert")
    assert "Total revenue represents gross income generated from fulfilled customer orders" in v_text_me
    assert meta_me["type"] == "metric"
    assert meta_me["status"] == "accepted"
    assert meta_me["confidence"] == 1.0
    assert meta_me["tables"] == ["orders"]
    assert meta_me["columns"] == ["total_amount"]
    assert meta_me["rule_name"] == "total_revenue"
    assert meta_me["metric_name"] == "total_revenue"
    assert meta_me["formula_sql"] == "SUM(total_amount)"

    # 4b. Metric Rule without evidence_json (uses description / fallback)
    metric_rule = KBKnowledgeRule(
        record_key="rule:metric:total_revenue",
        rule_type="metric",
        rule_name="total_revenue",
        description="Total revenue from all completed orders",
        target_table="orders",
        target_column="total_amount",
        formula_sql="SUM(total_amount)",
    )
    v_text_m, meta_m = _generate_vector_payload(metric_rule, "comp1", 100, "run1", "upsert")
    assert "Total revenue from all completed orders" in v_text_m
    assert meta_m["type"] == "metric"

    # 4c. Metric Rule without any prose (technical formula fallback)
    metric_rule_tech = KBKnowledgeRule(
        record_key="rule:metric:total_revenue",
        rule_type="metric",
        rule_name="total_revenue",
        target_table="orders",
        formula_sql="SUM(total_amount)",
    )
    v_text_tech, meta_tech = _generate_vector_payload(metric_rule_tech, "comp1", 100, "run1", "upsert")
    assert v_text_tech == "rule [metric]: total_revenue | formula: SUM(total_amount)"

    # 5. Constraint Rule
    constraint_rule = KBKnowledgeRule(
        record_key="rule:constraint:valid_status",
        rule_type="constraint",
        rule_name="valid_status",
        description="Status must be one of active, pending",
        target_table="orders",
        formula_sql="status IN ('active', 'pending')",
    )
    v_text_cs, meta_cs = _generate_vector_payload(constraint_rule, "comp1", 100, "run1", "upsert")
    assert meta_cs["type"] == "constraint"
    assert meta_cs["status"] == "accepted"
    assert meta_cs["tables"] == ["orders"]
    assert meta_cs["formula_sql"] == "status IN ('active', 'pending')"

    # 6. Unknown fallback record
    class UnknownObj:
        record_key = "unknown:123"

    v_text_u, meta_u = _generate_vector_payload(UnknownObj(), "comp1", 100, "run1", "upsert")
    assert meta_u["type"] == "unknown"
    assert meta_u["status"] == "accepted"
    assert meta_u["confidence"] == 1.0
    assert meta_u["tables"] == []
    assert meta_u["columns"] == []


@pytest.mark.asyncio
async def test_promote_run_subsequent_run_upserts_artifact(db_session):
    company_code = "comp_pub_upsert"
    connection_id = 300

    # First run
    run1 = _create_test_run(id=301, run_id="run_pub_301", company_code=company_code, connection_id=connection_id)
    db_session.add(run1)

    staged_ent1 = KBKnowledgeEntity(
        id=301,
        company_code=company_code,
        connection_id=connection_id,
        run_id="run_pub_301",
        record_key="entity:table:orders",
        entity_type="table",
        table_name="orders",
        approval_status=ApprovalStatus.APPROVED.value,
        governance_state=GovernanceState.APPROVED.value,
        is_current=0,
    )
    db_session.add(staged_ent1)
    await db_session.commit()

    res1 = await promote_run(
        db_session,
        company_code=company_code,
        connection_id=connection_id,
        run_id="run_pub_301",
    )
    assert res1.status == "success"

    stmt_art = select(KBPipelineArtifact).where(
        KBPipelineArtifact.company_code == company_code,
        KBPipelineArtifact.connection_id == connection_id,
    )
    art_res = await db_session.execute(stmt_art)
    art1 = art_res.scalar_one()
    assert art1.run_id == "run_pub_301"

    # Second run for same (company_code, connection_id)
    run2 = _create_test_run(id=302, run_id="run_pub_302", company_code=company_code, connection_id=connection_id)
    db_session.add(run2)

    staged_ent2 = KBKnowledgeEntity(
        id=302,
        company_code=company_code,
        connection_id=connection_id,
        run_id="run_pub_302",
        record_key="entity:table:customers",
        entity_type="table",
        table_name="customers",
        approval_status=ApprovalStatus.APPROVED.value,
        governance_state=GovernanceState.APPROVED.value,
        is_current=0,
    )
    db_session.add(staged_ent2)
    await db_session.commit()

    # Second promote_run should update existing artifact without uq_kb_company_connection conflict
    res2 = await promote_run(
        db_session,
        company_code=company_code,
        connection_id=connection_id,
        run_id="run_pub_302",
    )
    assert res2.status == "success"

    art_res2 = await db_session.execute(stmt_art)
    artifacts = art_res2.scalars().all()
    assert len(artifacts) == 1
    assert artifacts[0].run_id == "run_pub_302"
