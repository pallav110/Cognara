import json

import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker

from knowledge_base.governance.constants import ApprovalStatus, GovernanceState
from knowledge_base.governance.runtime_metric_service import promote_metric_learning_intent
from models import (
    Base,
    KBKnowledgeEntity,
    KBKnowledgeRule,
    KBVectorIndexRun,
    KBVectorOutbox,
    LearningIntent,
)


_pk = 90000


for _model in (KBKnowledgeEntity, KBKnowledgeRule, KBVectorOutbox, KBVectorIndexRun):
    @event.listens_for(_model, "before_insert")
    def _assign_id(mapper, connection, target):
        global _pk
        if getattr(target, "id", None) is None:
            _pk += 1
            target.id = _pk


class _AsyncSession:
    def __init__(self, sync_session):
        self.sync = sync_session

    async def execute(self, statement, *args, **kwargs):
        return self.sync.execute(statement, *args, **kwargs)

    async def flush(self):
        self.sync.flush()

    async def refresh(self, instance):
        self.sync.refresh(instance)

    def add(self, instance):
        self.sync.add(instance)


@pytest.fixture
def db_session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    yield _AsyncSession(session)
    session.close()


@pytest.mark.asyncio
async def test_metric_proposal_promotes_rdbms_rule_and_vector_outbox(db_session):
    entity = KBKnowledgeEntity(
        id=1,
        company_code="MAVEN_JUNE",
        connection_id=254,
        run_id="run_catalog",
        record_key="entity:column:purchase_orders:vendor_fk",
        entity_type="column",
        table_name="purchase_orders",
        column_name="vendor_fk",
        approval_status=ApprovalStatus.APPROVED.value,
        governance_state=GovernanceState.APPROVED.value,
        is_current=1,
        version=1,
    )
    learning = LearningIntent(
        id=10,
        company_id="MAVEN_JUNE",
        connection_id=254,
        user_id=144,
        session_id=4883,
        original_query="Which vendor type has the highest vendor organization count?",
        learning_type="metric_definition",
        extracted_rule="Count distinct vendors by vendor type",
        proposal_json=json.dumps({
            "metric_name": "vendor_organization_count",
            "table": "purchase_orders",
            "column": "vendor_fk",
            "aggregation": "COUNT_DISTINCT",
            "clarification_answer": "Count distinct vendor organizations",
        }),
        status="pending",
        instruction_point_id="00000000-0000-0000-0000-000000000010",
    )
    db_session.add(entity)
    db_session.add(learning)
    await db_session.flush()

    result = await promote_metric_learning_intent(
        db_session,
        learning_intent=learning,
        actor_id=144,
    )
    await db_session.flush()
    retry_result = await promote_metric_learning_intent(
        db_session,
        learning_intent=learning,
        actor_id=144,
    )
    await db_session.flush()

    rule = (
        await db_session.execute(
            select(KBKnowledgeRule).where(KBKnowledgeRule.record_key == result.record_key)
        )
    ).scalar_one()
    assert rule.is_current == 1
    assert rule.target_table == "purchase_orders"
    assert rule.target_column == "vendor_fk"
    assert rule.aggregation == "COUNT_DISTINCT"
    assert learning.applied_record_key == "rule:metric:vendor_organization_count"
    assert retry_result.record_key == result.record_key
    assert retry_result.version == result.version
    assert retry_result.outbox_count == 0

    outbox = (
        await db_session.execute(
            select(KBVectorOutbox).where(KBVectorOutbox.record_key == rule.record_key)
        )
    ).scalar_one()
    payload = json.loads(outbox.payload_json)
    assert payload["metadata"]["type"] == "metric"
    assert payload["metadata"]["structureddata"]["bound"] is True
    assert payload["metadata"]["structureddata"]["aggregation"] == "COUNT_DISTINCT"
    outbox_rows = (
        await db_session.execute(
            select(KBVectorOutbox).where(KBVectorOutbox.record_key == rule.record_key)
        )
    ).scalars().all()
    assert len(outbox_rows) == 1
