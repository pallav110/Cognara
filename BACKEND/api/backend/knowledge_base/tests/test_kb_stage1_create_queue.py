import hashlib
import inspect
import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from knowledge_base.governance import run_service
from knowledge_base.governance.constants import WorkflowState
from knowledge_base.governance.status_service import build_run_status_payload
from knowledge_base.governance.utils import canonical_json
from knowledge_base.hitl.schemas import RunPlan, Stage0CapabilityProfile, Stage1RunSnapshot
from knowledge_base.orchestrator.governed_jobs import _load_persisted_stage1_plan
from knowledge_base.orchestrator.incremental_pipeline import compute_run_plan
from models import KBPipelineRun, KBPipelineState
from routers.kb_creator import create_governed_kb_run


def _ready_profile() -> Stage0CapabilityProfile:
    now = datetime.now(timezone.utc)
    return Stage0CapabilityProfile.model_validate({
        "profile_id": "cap_test",
        "company_code": "COMP",
        "connection_id": 7,
        "created_by": 11,
        "verified_at": now,
        "expires_at": now + timedelta(minutes=15),
        "connection_config_fingerprint": "config-fp",
        "status": "ready",
        "dialect": "mysql",
        "server_version": "8.0",
        "read_only_verified": True,
        "supports_source_comments": True,
        "supports_statement_timeout": True,
        "timeout_strategy": "connector_capability",
        "metadata_access": {"tables": True, "columns": True, "keys": True, "comments": True},
        "connection_health": "ready",
        "probe_details": {
            "reachability": "passed",
            "read_only": "passed",
            "metadata": "passed",
            "timeout": "passed",
        },
    })


def _snapshot_for(plan: RunPlan) -> str:
    plan_json = canonical_json(plan.model_dump(mode="json"))
    profile = _ready_profile()
    snapshot = Stage1RunSnapshot.model_validate({
        "created_at": datetime.now(timezone.utc),
        "company_code": "COMP",
        "connection_id": 7,
        "created_by": 11,
        "capability_profile": {
            "profile_id": profile.profile_id,
            "profile_version": profile.profile_version,
            "verified_at": profile.verified_at,
            "expires_at": profile.expires_at,
            "dialect": profile.dialect,
            "read_only_verified": profile.read_only_verified,
            "supports_source_comments": profile.supports_source_comments,
            "supports_statement_timeout": profile.supports_statement_timeout,
            "metadata_access": profile.metadata_access.model_dump(),
            "connection_health": profile.connection_health,
        },
        "configuration": {"value_grounding_enabled": plan.mode == "value_update"},
        "execution_plan": plan.model_dump(mode="json"),
        "execution_plan_checksum": hashlib.sha256(plan_json.encode()).hexdigest(),
    })
    return canonical_json(snapshot.model_dump(mode="json"))


@pytest.mark.asyncio
async def test_explicit_snapshotted_config_controls_mode_not_worker_environment():
    previous = KBPipelineState(
        company_code="COMP",
        connection_id=7,
        snapshot={"tables": {"users": {"columns": [{"name": "id", "type": "int"}]}}},
        doc_hashes={},
    )
    state_result = MagicMock()
    state_result.scalar_one_or_none.return_value = previous
    empty_result = MagicMock()
    empty_result.scalars.return_value.all.return_value = []
    db = AsyncMock()
    db.execute.side_effect = lambda stmt: (
        state_result if "kb_pipeline_state" in str(stmt) else empty_result
    )
    schema = {"tables": {"users": {"columns": [{"name": "id", "type": "int"}]}}}

    with patch("config.settings.ENABLE_VALUE_GROUNDING", True):
        disabled = await compute_run_plan(
            db, "COMP", 7, schema_snapshot=schema, document_manifest=[],
            value_grounding_enabled=False,
        )
    with patch("config.settings.ENABLE_VALUE_GROUNDING", False):
        enabled = await compute_run_plan(
            db, "COMP", 7, schema_snapshot=schema, document_manifest=[],
            value_grounding_enabled=True,
        )

    assert disabled.mode == "no_op"
    assert enabled.mode == "value_update"


def test_worker_uses_validated_immutable_snapshot_plan():
    plan = RunPlan(mode="value_update", affected_tables=["users"])
    run = KBPipelineRun(
        input_snapshot_version=1,
        capability_config_snapshot_json=_snapshot_for(plan),
        plan_json=canonical_json(plan.model_dump(mode="json")),
    )

    loaded, payload = _load_persisted_stage1_plan(run)

    assert loaded.mode == "value_update"
    assert payload["affected_tables"] == ["users"]


def test_worker_rejects_missing_or_tampered_persisted_plan():
    plan = RunPlan(mode="no_op")
    missing = KBPipelineRun(input_snapshot_version=1, plan_json=None)
    with pytest.raises(ValueError, match="missing"):
        _load_persisted_stage1_plan(missing)

    tampered = KBPipelineRun(
        input_snapshot_version=1,
        capability_config_snapshot_json=_snapshot_for(plan).replace(
            '"execution_plan_checksum":"', '"execution_plan_checksum":"bad'
        ),
        plan_json=canonical_json(plan.model_dump(mode="json")),
    )
    with pytest.raises(ValueError, match="checksum"):
        _load_persisted_stage1_plan(tampered)

    divergent = KBPipelineRun(
        input_snapshot_version=1,
        capability_config_snapshot_json=_snapshot_for(plan),
        plan_json=canonical_json(
            RunPlan(mode="value_update", affected_tables=["users"]).model_dump(mode="json")
        ),
    )
    with pytest.raises(ValueError, match="does not match"):
        _load_persisted_stage1_plan(divergent)


@pytest.mark.asyncio
async def test_create_run_refuses_planless_durable_row():
    db = AsyncMock()
    with pytest.raises(ValueError, match="execution plan"):
        await run_service.create_run(
            db,
            run_id="run_missing",
            company_code="COMP",
            connection_id=7,
            created_by=11,
            schema_snapshot={"tables": {}},
            document_manifest=[],
            plan_json=None,
        )
    db.add.assert_not_called()


def test_create_endpoint_is_queue_only():
    source = inspect.getsource(create_governed_kb_run)

    assert "execute_no_op_run" not in source
    assert "execute_value_update_run" not in source
    assert "dispatch_kb_segment_a" in source
    assert "capability_config_snapshot=" in source
    assert "ensure_connection_table_metadata" not in source
    assert "get_langchain_db" not in source


@pytest.mark.parametrize("mode", ["no_op", "value_update", "fresh"])
@pytest.mark.asyncio
async def test_every_mode_is_persisted_then_dispatched(mode):
    table = MagicMock(
        table_name="users",
        schema_info='{"columns":[{"name":"id","type":"int"}]}',
        description=None,
    )
    tables_result = MagicMock()
    tables_result.scalars.return_value.all.return_value = [table]
    docs_result = MagicMock()
    docs_result.scalars.return_value.all.return_value = []
    active_result = MagicMock()
    active_result.scalar_one_or_none.return_value = None
    locked_connection_result = MagicMock()
    db = AsyncMock()

    connection = MagicMock(
        id=7,
        company_code="COMP",
        is_read_only=1,
        isConnected=1,
        type="mysql",
        statement_timeout_ms=30000,
        host="db.example.test",
        port=3306,
        database="analytics",
        username="reader",
        encrypted_password="ciphertext",
        schema_name=None,
        ssl_mode="prefer",
    )
    locked_connection_result.scalar_one.return_value = connection
    db.execute.side_effect = [
        locked_connection_result,
        tables_result,
        docs_result,
        active_result,
    ]
    user = MagicMock(company_id="COMP", id=11)
    plan = RunPlan(mode=mode, snapshot={"tables": {"users": {}}})
    durable_run = KBPipelineRun(
        run_id="run_test",
        company_code="COMP",
        connection_id=7,
        workflow_state="created",
        schema_fingerprint="fp",
        queue_name="kb_build",
        dispatch_status="retry_pending",
    )

    with (
        patch("routers.kb_creator._require_connection_access", new=AsyncMock(return_value=connection)),
        patch(
            "knowledge_base.governance.capability_service.require_fresh_ready_profile",
            new=AsyncMock(return_value=_ready_profile()),
        ),
        patch(
            "knowledge_base.orchestrator.incremental_pipeline.compute_run_plan",
            new=AsyncMock(return_value=plan),
        ),
        patch(
            "knowledge_base.governance.run_service.create_run",
            new=AsyncMock(return_value=durable_run),
        ) as create,
        patch(
            "services.job_dispatcher.dispatch_kb_segment_a",
            new=AsyncMock(return_value={"status": "enqueued"}),
        ) as dispatch,
        patch(
            "knowledge_base.governance.status_service.build_run_status_payload",
            new=AsyncMock(return_value={"workflow_state": "created", "dispatch_status": "accepted"}),
        ),
    ):
        response = await create_governed_kb_run(
            connection_id=7,
            payload=None,
            current_user=user,
            db=db,
        )

    assert create.await_args.kwargs["plan_json"]
    assert create.await_args.kwargs["capability_config_snapshot"]
    schema_snapshot = create.await_args.kwargs["schema_snapshot"]
    assert schema_snapshot["schema_snapshot_version"] == 2
    assert schema_snapshot["foreign_keys"] == []
    assert "foreign_keys" not in schema_snapshot["tables"]["users"]
    dispatch.assert_awaited_once_with(create.await_args.kwargs["run_id"])
    assert db.commit.await_count == 2
    assert response == {"workflow_state": "created", "dispatch_status": "accepted"}


@pytest.mark.asyncio
async def test_create_manifest_hashes_ready_document_content_for_incremental_planning():
    table = MagicMock(
        table_name="orders",
        schema_info='{"columns":[{"name":"id","type":"int"}]}',
        description=None,
    )
    tables_result = MagicMock()
    tables_result.scalars.return_value.all.return_value = [table]
    document = MagicMock(
        id=41,
        file_name="olist.md",
        file_url="https://files.example.test/olist.md",
        file_key="P2OL/config_file/olist-object",
        context="  verified Olist context\n",
        context_status="ready",
        readable_summary="Olist summary",
        updated_at=datetime(2026, 9, 1, tzinfo=timezone.utc),
    )
    docs_result = MagicMock()
    docs_result.scalars.return_value.all.return_value = [document]
    active_result = MagicMock()
    active_result.scalar_one_or_none.return_value = None
    locked_connection_result = MagicMock()
    connection = MagicMock(id=7, company_code="COMP", statement_timeout_ms=30000)
    locked_connection_result.scalar_one.return_value = connection
    db = AsyncMock()
    db.execute.side_effect = [
        locked_connection_result,
        tables_result,
        docs_result,
        active_result,
    ]
    user = MagicMock(company_id="COMP", id=11)
    plan = RunPlan(mode="doc_update")
    durable_run = KBPipelineRun(
        run_id="run_doc_update",
        company_code="COMP",
        connection_id=7,
        workflow_state="created",
        dispatch_status="retry_pending",
    )

    with (
        patch("routers.kb_creator._require_connection_access", new=AsyncMock(return_value=connection)),
        patch(
            "knowledge_base.governance.capability_service.require_fresh_ready_profile",
            new=AsyncMock(return_value=_ready_profile()),
        ),
        patch(
            "knowledge_base.orchestrator.incremental_pipeline.compute_run_plan",
            new=AsyncMock(return_value=plan),
        ) as compute,
        patch(
            "knowledge_base.governance.run_service.create_run",
            new=AsyncMock(return_value=durable_run),
        ) as create,
        patch(
            "services.job_dispatcher.dispatch_kb_segment_a",
            new=AsyncMock(return_value={"status": "enqueued"}),
        ),
        patch(
            "knowledge_base.governance.status_service.build_run_status_payload",
            new=AsyncMock(return_value={"workflow_state": "created"}),
        ),
    ):
        await create_governed_kb_run(
            connection_id=7,
            payload=None,
            current_user=user,
            db=db,
        )

    expected_hash = hashlib.sha256(b"P2OL/config_file/olist-object").hexdigest()
    manifest = compute.await_args.kwargs["document_manifest"]
    assert manifest[0]["content_hash"] == expected_hash
    assert create.await_args.kwargs["document_manifest"] == manifest


@pytest.mark.asyncio
async def test_client_gone_after_create_commit_leaves_same_run_recoverable():
    table = MagicMock(
        table_name="orders",
        schema_info='{"columns":[{"name":"id","type":"int"}]}',
        description=None,
    )
    tables_result = MagicMock()
    tables_result.scalars.return_value.all.return_value = [table]
    docs_result = MagicMock()
    docs_result.scalars.return_value.all.return_value = []
    active_result = MagicMock()
    active_result.scalar_one_or_none.return_value = None
    locked_connection_result = MagicMock()
    connection = MagicMock(
        id=7,
        company_code="COMP",
        statement_timeout_ms=30000,
    )
    locked_connection_result.scalar_one.return_value = connection
    db = AsyncMock()
    db.execute.side_effect = [
        locked_connection_result,
        tables_result,
        docs_result,
        active_result,
    ]
    user = MagicMock(company_id="COMP", id=11)
    plan = RunPlan(mode="fresh", snapshot={"tables": {"orders": {}}})
    durable_run = KBPipelineRun(
        run_id="run_committed",
        company_code="COMP",
        connection_id=7,
        workflow_state=WorkflowState.CREATED.value,
        dispatch_status="retry_pending",
    )

    async def client_gone_after_commit(run_id):
        assert run_id
        assert db.commit.await_count == 1
        raise asyncio.CancelledError()

    with (
        patch("routers.kb_creator._require_connection_access", new=AsyncMock(return_value=connection)),
        patch(
            "knowledge_base.governance.capability_service.require_fresh_ready_profile",
            new=AsyncMock(return_value=_ready_profile()),
        ),
        patch(
            "knowledge_base.orchestrator.incremental_pipeline.compute_run_plan",
            new=AsyncMock(return_value=plan),
        ),
        patch(
            "knowledge_base.governance.run_service.create_run",
            new=AsyncMock(return_value=durable_run),
        ) as create,
        patch(
            "services.job_dispatcher.dispatch_kb_segment_a",
            new=AsyncMock(side_effect=client_gone_after_commit),
        ),
    ):
        with pytest.raises(asyncio.CancelledError):
            await create_governed_kb_run(
                connection_id=7,
                payload=None,
                current_user=user,
                db=db,
            )

    assert create.await_count == 1
    assert db.commit.await_count == 1
    assert durable_run.run_id == "run_committed"
    assert durable_run.workflow_state == WorkflowState.CREATED.value
    assert durable_run.dispatch_status == "retry_pending"


@pytest.mark.asyncio
async def test_canonical_created_status_contains_stage1_contract():
    now = datetime.now(timezone.utc)
    run = KBPipelineRun(
        run_id="run_status",
        company_code="COMP",
        connection_id=7,
        created_by=11,
        priority=5,
        workflow_state="created",
        current_round=0,
        schema_fingerprint="fp",
        schema_snapshot_json="{}",
        document_manifest_json="[]",
        plan_json='{"mode":"no_op","plan_version":1}',
        queue_name="kb_build",
        dispatch_status="accepted",
        queued_at=now,
        last_progress_at=now,
        created_at=now,
        updated_at=now,
    )

    payload = await build_run_status_payload(
        AsyncMock(), company_code="COMP", run_id=run.run_id, run=run
    )

    assert payload["workflow_state"] == "created"
    assert payload["queue"] == "kb_build"
    assert payload["dispatch_status"] == "accepted"
    assert payload["queued_at"]
    assert payload["last_progress_at"]
    assert payload["knowledge_published"] is False
    assert payload["search_ready"] is False
    assert payload["blocking_reason"] is None
    assert payload["technical_discovery"] is None
    assert payload["technical_discovery_ready"] is False
    assert payload["technical_output_counts"] is None
    assert payload["status_endpoint"] == "/kb/runs/run_status/status"
    assert payload["events_endpoint"] == "/kb/runs/run_status/events"
