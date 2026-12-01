import json
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker

from models import (
    AdminQueryTrainingExample,
    AgentRun,
    Base,
    KBEvaluationRerunQueue,
    KBKnowledgeEntity,
    KBKnowledgeRule,
    KBPipelineState,
)
from knowledge_base.hitl.schemas import RunPlan
from knowledge_base.governance.utils import generate_relationship_key
from knowledge_base.orchestrator.incremental_pipeline import (
    _example_sql_touches_schema_impact,
    apply_schema_impact,
    compute_run_plan,
    diff_schema_relationships,
    diff_schema_snapshots,
)


class AsyncSessionAdapter:
    def __init__(self, session):
        self.sync = session

    async def execute(self, statement, *args, **kwargs):
        return self.sync.execute(statement, *args, **kwargs)

    async def commit(self):
        self.sync.commit()

    async def flush(self):
        self.sync.flush()

    def add(self, value):
        self.sync.add(value)

    async def __aenter__(self):
        return self

    async def __aexit__(self, _exc_type, _exc, _tb):
        return None


@event.listens_for(KBEvaluationRerunQueue, "before_insert")
def _assign_queue_id(_mapper, _connection, target):
    if target.id is None:
        target.id = 1


@pytest.fixture
def db_session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    yield AsyncSessionAdapter(session)
    session.close()


def _snapshot(columns, foreign_keys=None):
    return {
        "tables": {
            "orders": {
                "columns": [
                    {"name": name, "type": data_type}
                    for name, data_type in columns
                ]
            },
            "customers": {"columns": [{"name": "id", "type": "int"}]},
        },
        "foreign_keys": foreign_keys or [],
    }


def test_rename_column_is_delete_plus_add():
    previous = _snapshot([("id", "int"), ("customer_id", "int")])
    incoming = _snapshot([("id", "int"), ("buyer_id", "int")])

    _, changed, _, deleted = diff_schema_snapshots(previous, incoming)

    assert changed["orders"] == {"buyer_id"}
    assert deleted["orders"] == {"customer_id"}


def test_change_column_type_is_detected():
    previous = _snapshot([("id", "int"), ("amount", "decimal")])
    incoming = _snapshot([("id", "int"), ("amount", "bigint")])

    _, changed, _, deleted = diff_schema_snapshots(previous, incoming)

    assert changed["orders"] == {"amount"}
    assert deleted == {}


def test_change_relationship_is_remove_plus_add():
    previous = _snapshot([("id", "int"), ("customer_id", "int")])
    previous["tables"]["orders"]["foreign_keys"] = [
        {"column": "customer_id", "ref_table": "customers", "ref_column": "id"}
    ]
    incoming = _snapshot([("id", "int"), ("buyer_id", "int")])
    incoming["tables"]["orders"]["foreign_keys"] = [
        {"column": "buyer_id", "ref_table": "customers", "ref_column": "id"}
    ]

    changes = diff_schema_relationships(previous, incoming)

    assert {change["change"] for change in changes} == {"added", "removed"}
    assert {change["left_column"] for change in changes} == {"customer_id", "buyer_id"}


@pytest.mark.asyncio
async def test_added_relationship_propagates_to_dependents(db_session):
    previous = _snapshot([("id", "int"), ("customer_id", "int")])
    incoming = _snapshot([("id", "int"), ("customer_id", "int")])
    incoming["tables"]["orders"]["foreign_keys"] = [
        {"column": "customer_id", "ref_table": "customers", "ref_column": "id"}
    ]
    relationship_key = generate_relationship_key(
        "orders", "customer_id", "customers", "id"
    )
    db_session.add(
        KBPipelineState(
            id=2,
            company_code="COMP",
            connection_id=8,
            snapshot=previous,
            doc_hashes={},
        )
    )
    db_session.add(
        KBKnowledgeRule(
            id=33,
            company_code="COMP",
            connection_id=8,
            record_key="rule:metric:orders_by_customer",
            rule_type="metric",
            rule_name="orders_by_customer",
            dependency_keys_json=json.dumps([relationship_key]),
            is_current=1,
            governance_state="approved",
            approval_status="approved",
        )
    )
    await db_session.commit()

    plan = await compute_run_plan(
        db_session,
        "COMP",
        8,
        schema_snapshot=incoming,
        document_manifest=[],
        run_id="run_added_relationship",
    )

    assert relationship_key in plan.affected_record_keys
    assert "rule:metric:orders_by_customer" in plan.affected_record_keys


def test_example_matching_is_surgical():
    plan = RunPlan(
        mode="ddl_update",
        changed_tables={"orders"},
        changed_columns={"orders": {"new_note", "amount"}},
        new_columns={"orders": ["new_note"]},
        modified_columns={"orders": {"amount"}},
    )

    assert _example_sql_touches_schema_impact("SELECT amount FROM orders", plan)
    assert _example_sql_touches_schema_impact("SELECT * FROM orders", plan)
    assert _example_sql_touches_schema_impact("SELECT o.* FROM orders AS o", plan)
    assert not _example_sql_touches_schema_impact("SELECT id FROM orders", plan)
    assert not _example_sql_touches_schema_impact("", plan)


@pytest.mark.asyncio
async def test_type_change_cascades_only_to_column_dependents(db_session):
    previous = _snapshot([("id", "int"), ("amount", "decimal")])
    incoming = _snapshot([("id", "int"), ("amount", "bigint")])
    db_session.add(
        KBPipelineState(
            id=1,
            company_code="COMP",
            connection_id=7,
            snapshot=previous,
            doc_hashes={},
        )
    )
    rows = [
        KBKnowledgeEntity(
            id=30,
            company_code="COMP",
            connection_id=7,
            record_key="entity:column:orders:amount",
            entity_type="column",
            table_name="Orders",
            column_name="Amount",
            is_current=1,
            governance_state="approved",
            approval_status="approved",
        ),
        KBKnowledgeRule(
            id=31,
            company_code="COMP",
            connection_id=7,
            record_key="rule:metric:revenue",
            rule_type="metric",
            rule_name="revenue",
            dependency_keys_json='["entity:column:orders:amount"]',
            is_current=1,
            governance_state="approved",
            approval_status="approved",
        ),
        KBKnowledgeRule(
            id=32,
            company_code="COMP",
            connection_id=7,
            record_key="rule:metric:order_count",
            rule_type="metric",
            rule_name="order_count",
            dependency_keys_json='["entity:column:orders:id"]',
            is_current=1,
            governance_state="approved",
            approval_status="approved",
        ),
    ]
    for row in rows:
        db_session.add(row)
    await db_session.commit()

    plan = await compute_run_plan(
        db_session,
        "COMP",
        7,
        schema_snapshot=incoming,
        document_manifest=[],
        run_id="run_type_change",
    )

    assert plan.modified_columns == {"orders": {"amount"}}
    assert "entity:column:orders:amount" in plan.affected_record_keys
    assert "rule:metric:revenue" in plan.affected_record_keys
    assert "rule:metric:order_count" in plan.reused_record_keys


@pytest.mark.asyncio
async def test_drop_column_invalidates_only_impacted_records_and_examples(db_session):
    impacted = KBKnowledgeEntity(
        id=10,
        company_code="COMP",
        connection_id=7,
        record_key="entity:column:orders:customer_id",
        entity_type="column",
        table_name="orders",
        column_name="customer_id",
        is_current=1,
        governance_state="approved",
        approval_status="approved",
    )
    unaffected = KBKnowledgeEntity(
        id=11,
        company_code="COMP",
        connection_id=7,
        record_key="entity:column:orders:id",
        entity_type="column",
        table_name="orders",
        column_name="id",
        is_current=1,
        governance_state="approved",
        approval_status="approved",
    )
    affected_example = AdminQueryTrainingExample(
        id=20,
        company_id="COMP",
        connection_id=7,
        question="Orders by customer",
        sql_query="SELECT customer_id, COUNT(*) FROM orders GROUP BY customer_id",
        is_active=1,
    )
    unaffected_example = AdminQueryTrainingExample(
        id=21,
        company_id="COMP",
        connection_id=7,
        question="Order ids",
        sql_query="SELECT id FROM orders",
        is_active=1,
    )
    for row in (impacted, unaffected, affected_example, unaffected_example):
        db_session.add(row)
    await db_session.commit()

    plan = RunPlan(
        mode="ddl_update",
        deleted_columns={"orders": {"customer_id"}},
        affected_tables=["orders"],
        affected_record_keys={"entity:column:orders:customer_id"},
    )
    with patch(
        "knowledge_base.governance.publication_service.enqueue_vector_outbox_for_promoted_rows",
        new=AsyncMock(return_value=1),
    ), patch(
        "knowledge_base.storage.qdrant_kb_store.delete_kb_values_by_table",
        new=AsyncMock(return_value=0),
    ), patch(
        "knowledge_base.storage.qdrant_kb_store.delete_kb_values_by_column",
        new=AsyncMock(return_value=3),
    ), patch(
        "services.vector_db.delete_training_example",
    ), patch(
        "services.vector_db.delete_context_rule",
    ), patch(
        "services.query_memory_cache.invalidate_for_connection",
        new=AsyncMock(),
    ), patch(
        "asyncio.to_thread",
        new=AsyncMock(return_value=None),
    ):
        result = await apply_schema_impact(
            db_session,
            company_code="COMP",
            connection_id=7,
            run_id="run_impact",
            plan=plan,
        )
        retry_result = await apply_schema_impact(
            db_session,
            company_code="COMP",
            connection_id=7,
            run_id="run_impact",
            plan=plan,
        )

    assert impacted.governance_state == "stale"
    assert unaffected.governance_state == "approved"
    assert affected_example.is_active == 0
    assert unaffected_example.is_active == 1
    assert result == {
        "stale_records": 1,
        "vector_deletes_queued": 1,
        "examples_invalidated": 1,
        "evaluations_queued": 1,
        "value_vectors_deleted": 3,
    }
    assert retry_result["examples_invalidated"] == 1
    assert retry_result["evaluations_queued"] == 1
    queued = (await db_session.execute(select(KBEvaluationRerunQueue))).scalar_one()
    assert queued.status == "pending"


@pytest.mark.asyncio
async def test_evaluation_queue_dispatches_and_reconciles_agent_run(db_session):
    from knowledge_base.governance.evaluation_rerun_worker import (
        drain_evaluation_rerun_queue,
        reconcile_evaluation_reruns,
    )

    db_session.add(
        AdminQueryTrainingExample(
            id=40,
            company_id="COMP",
            connection_id=7,
            created_by_user_id=99,
            question="Total order amount",
            sql_query="SELECT SUM(amount) FROM orders",
            is_active=0,
        )
    )
    db_session.add(
        KBEvaluationRerunQueue(
            id=2,
            company_code="COMP",
            connection_id=7,
            run_id="run_eval",
            impacted_record_keys_json="[]",
            affected_tables_json='["orders"]',
            affected_columns_json='{"orders":["amount"]}',
            affected_relationships_json="[]",
            invalidated_example_ids_json="[40]",
            status="pending",
        )
    )
    await db_session.commit()

    with patch(
        "knowledge_base.governance.evaluation_rerun_worker.db_manager.SessionLocal",
        return_value=db_session,
    ), patch(
        "services.job_dispatcher.dispatch_agent_step",
        new=AsyncMock(return_value={"status": "spawned"}),
    ) as dispatch:
        result = await drain_evaluation_rerun_queue()

        queue = (
            await db_session.execute(
                select(KBEvaluationRerunQueue).where(
                    KBEvaluationRerunQueue.run_id == "run_eval"
                )
            )
        ).scalar_one()
        run = (
            await db_session.execute(
                select(AgentRun).where(
                    AgentRun.source_type == "kb_evaluation_rerun"
                )
            )
        ).scalar_one()
        assert queue.status == "dispatched"
        assert result["runs_dispatched"] == 1
        dispatch.assert_awaited_once()

        run.status = "completed"
        run.output_json = '{"generated_sql":"SELECT SUM(amount) FROM orders;"}'
        await db_session.commit()
        assert await reconcile_evaluation_reruns() == 1

    assert queue.status == "completed"
    assert json.loads(queue.result_json)["evaluations"][0]["sql_match"] is True
