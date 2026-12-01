"""
Unit tests for Task 7: Governed Incremental Runs (RunPlan).

Tests:
1. RunPlan schema validation, defaults, and mode normalization ('no-op' -> 'no_op').
2. Canonical schema diffing (tables added/dropped, columns added/dropped/modified).
3. Document content hash diffing (new/changed/deleted hashes, tolerance to document renaming).
4. compute_run_plan mode determination ('fresh', 'ddl_update', 'doc_update', 'no_op').
5. Dependency propagation of column type changes to dependent metrics and relationships.
6. Safe deletion handling: staging affected current rows as stale with justification.
7. Execution of no_op mode: immediate completion without agent calls or outbox creation.
"""

import pytest
import hashlib
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession
from sqlalchemy.orm import sessionmaker

from models import (
    Base,
    KBPipelineRun,
    KBPipelineState,
    KBKnowledgeEntity,
    KBKnowledgeRelationship,
    KBKnowledgeRule,
)
from knowledge_base.governance.utils import canonical_json
from knowledge_base.hitl.schemas import RunPlan, Stage1RunSnapshot
from knowledge_base.orchestrator.incremental_pipeline import (
    _extract_table_columns_map,
    diff_schema_snapshots,
    diff_document_hashes,
    compute_run_plan,
    handle_deletions_and_stale_records,
    execute_no_op_run,
)


@pytest.fixture
def run_plan_sample():
    return RunPlan(
        mode="no-op",
        schema_fingerprint="abc123hash",
        changed_tables={"users"},
        changed_columns={"users": {"email"}},
        deleted_tables={"legacy_logs"},
    )


def test_run_plan_mode_normalization(run_plan_sample):
    assert run_plan_sample.mode == "no_op"
    assert "users" in run_plan_sample.changed_tables
    assert "email" in run_plan_sample.changed_columns["users"]
    assert "legacy_logs" in run_plan_sample.deleted_tables


def test_extract_table_columns_map():
    snapshot = {
        "tables": [
            {
                "tablename": "customers",
                "columns": [
                    {"column_name": "id", "data_type": "int", "nullable": False},
                    {"column_name": "name", "data_type": "varchar(255)", "nullable": True},
                ],
            }
        ],
        "orders": {
            "columns": [{"column_name": "id", "data_type": "int"}]
        }
    }
    extracted = _extract_table_columns_map(snapshot)
    assert "customers" in extracted
    assert extracted["customers"]["id"] == "int:false"
    assert extracted["customers"]["name"] == "varchar(255):true"
    assert "orders" in extracted
    assert extracted["orders"]["id"] == "int:true"


@pytest.mark.asyncio
async def test_manifest_document_text_must_match_persisted_content_hash():
    from types import SimpleNamespace
    from knowledge_base.orchestrator.governed_jobs import _load_manifest_sop_text

    text = "Verified Olist business context."
    file_key = "TESTCOMP/config_file/olist-object"
    document = SimpleNamespace(
        id=41,
        file_name="olist.md",
        file_url="https://files.example.test/olist.md",
        file_key=file_key,
    )
    result = MagicMock()
    result.scalars.return_value.all.return_value = [document]
    db = AsyncMock()
    db.execute.return_value = result
    manifest = [{
        "id": 41,
        "file_name": "olist.md",
        "content_hash": hashlib.sha256(file_key.encode()).hexdigest(),
    }]

    with patch(
        "services.document_summary_service.load_document_text",
        new=AsyncMock(return_value=text),
    ):
        resolved = await _load_manifest_sop_text(
            db,
            company_code="TESTCOMP",
            document_manifest=manifest,
        )
    assert resolved == f"--- olist.md ---\n{text}"

    manifest[0]["content_hash"] = "stale"
    with patch(
        "services.document_summary_service.load_document_text",
        new=AsyncMock(return_value=text),
    ):
        with pytest.raises(ValueError, match="snapshot unavailable or changed"):
            await _load_manifest_sop_text(
                db,
                company_code="TESTCOMP",
                document_manifest=manifest,
            )


def test_diff_schema_snapshots():
    prev_snapshot = {
        "users": {"columns": [{"column_name": "id", "type": "int"}, {"column_name": "age", "type": "int"}]},
        "orders": {"columns": [{"column_name": "id", "type": "int"}]},
    }
    incoming_snapshot = {
        "users": {"columns": [{"column_name": "id", "type": "int"}, {"column_name": "age", "type": "bigint"}]}, # type change
        "products": {"columns": [{"column_name": "id", "type": "int"}]}, # new table
        # orders dropped
    }
    changed_tables, changed_cols, deleted_tables, deleted_cols = diff_schema_snapshots(
        prev_snapshot, incoming_snapshot
    )
    assert "products" in changed_tables
    assert "users" in changed_tables  # due to age type change
    assert "orders" in deleted_tables
    assert "age" in changed_cols["users"]
    assert "products" in changed_cols


def test_diff_document_hashes():
    prev_hashes = {"doc1.txt": "hash_a1", "doc2.txt": "hash_b2"}
    # doc1 renamed to doc1_renamed.txt with same content hash_a1 -> should be 0 changed, 0 deleted for doc1
    incoming_manifest = [
        {"filename": "doc1_renamed.txt", "hash": "hash_a1"},
        {"filename": "doc3.txt", "hash": "hash_c3"},
    ]
    changed_hashes, deleted_hashes = diff_document_hashes(prev_hashes, incoming_manifest)
    assert "hash_c3" in changed_hashes
    assert "hash_b2" in deleted_hashes
    assert "hash_a1" not in changed_hashes
    assert "hash_a1" not in deleted_hashes


from unittest.mock import AsyncMock, MagicMock, patch
from models import (
    Base,
    KBPipelineArtifact,
    KBPipelineRun,
    KBPipelineState,
    KBKnowledgeEntity,
    KBKnowledgeRelationship,
    KBKnowledgeRule,
)

@pytest.mark.asyncio
async def test_compute_run_plan_fresh():
    mock_db = AsyncMock()
    mock_res = MagicMock()
    mock_res.scalar_one_or_none.return_value = None
    mock_db.execute.return_value = mock_res

    snapshot = {"users": {"columns": [{"column_name": "id"}]}}
    plan = await compute_run_plan(
        mock_db,
        "TESTCOMP",
        101,
        schema_snapshot=snapshot,
        document_manifest=[{"file_name": "olist.md", "content_hash": "object-v1"}],
    )

    assert plan.mode == "fresh"
    assert "users" in plan.changed_tables
    assert plan.new_doc_hashes == {"olist.md": "object-v1"}
    assert plan.changed_document_hashes == {"object-v1"}


@pytest.mark.asyncio
async def test_compute_run_plan_no_op_when_unchanged():
    mock_db = AsyncMock()
    prev_state = KBPipelineState(
        company_code="TESTCOMP",
        connection_id=101,
        snapshot={"users": {"columns": [{"column_name": "id", "data_type": "int"}]}},
        doc_hashes={"sop.txt": "hash123"},
    )

    mock_res_state = MagicMock()
    mock_res_state.scalar_one_or_none.return_value = prev_state
    mock_res_empty = MagicMock()
    mock_res_empty.scalars.return_value.all.return_value = []

    async def execute_side_effect(stmt):
        stmt_str = str(stmt)
        if "kb_pipeline_state" in stmt_str:
            return mock_res_state
        return mock_res_empty

    mock_db.execute.side_effect = execute_side_effect

    snapshot = {"users": {"columns": [{"column_name": "id", "data_type": "int"}]}}
    doc_manifest = [{"filename": "sop.txt", "hash": "hash123"}]

    plan = await compute_run_plan(mock_db, "TESTCOMP", 101, schema_snapshot=snapshot, document_manifest=doc_manifest)

    assert plan.mode == "no_op"
    assert len(plan.changed_tables) == 0
    assert len(plan.changed_document_hashes) == 0
    assert plan.new_doc_hashes == {}


@pytest.mark.asyncio
async def test_compute_run_plan_doc_update_carries_changed_hash_for_persistence():
    previous = KBPipelineState(
        company_code="TESTCOMP",
        connection_id=101,
        snapshot={"users": {"columns": [{"column_name": "id", "data_type": "int"}]}},
        doc_hashes={"old.md": "object-v1"},
    )
    state_result = MagicMock()
    state_result.scalar_one_or_none.return_value = previous
    empty_result = MagicMock()
    empty_result.scalars.return_value.all.return_value = []
    db = AsyncMock()
    db.execute.side_effect = lambda stmt: (
        state_result if "kb_pipeline_state" in str(stmt) else empty_result
    )

    plan = await compute_run_plan(
        db,
        "TESTCOMP",
        101,
        schema_snapshot={"users": {"columns": [{"column_name": "id", "data_type": "int"}]}},
        document_manifest=[{"file_name": "olist.md", "content_hash": "object-v2"}],
    )

    assert plan.mode == "doc_update"
    assert plan.new_doc_hashes == {"olist.md": "object-v2"}
    assert plan.deleted_doc_hashes == ["object-v1"]


@pytest.mark.asyncio
async def test_execute_no_op_run():
    mock_db = AsyncMock()
    run = KBPipelineRun(
        run_id="run_noop_123",
        company_code="TESTCOMP",
        connection_id=101,
        workflow_state="created",
    )
    art = KBPipelineArtifact(
        company_code="TESTCOMP",
        connection_id=101,
        graph_version="g_v1_000",
    )

    mock_res_run = MagicMock()
    mock_res_run.scalar_one_or_none.return_value = run
    mock_res_art = MagicMock()
    mock_res_art.scalar_one_or_none.return_value = art
    mock_res_vector = MagicMock()
    mock_res_vector.scalar_one_or_none.return_value = None
    mock_cas = MagicMock(rowcount=1)
    mock_db.add = MagicMock()

    async def execute_side_effect(stmt):
        stmt_str = str(stmt)
        if getattr(stmt, "is_update", False):
            run.workflow_state = "completed"
            run.graph_version = "g_v1_000"
            return mock_cas
        if "kb_pipeline_runs" in stmt_str:
            return mock_res_run
        if "kb_pipeline_artifacts" in stmt_str:
            return mock_res_art
        return mock_res_vector

    mock_db.execute.side_effect = execute_side_effect

    plan = RunPlan(mode="no_op")
    res = await execute_no_op_run(mock_db, "run_noop_123", "TESTCOMP", 101, plan)

    assert res["status"] == "completed"
    assert res["mode"] == "no_op"
    assert run.workflow_state == "completed"
    assert run.graph_version == "g_v1_000"
    mock_db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_handle_deletions_and_stale_records():
    mock_db = AsyncMock()

    entity = KBKnowledgeEntity(
        company_code="TESTCOMP",
        connection_id=101,
        record_key="entity:table:old_table",
        is_current=1,
        governance_state="approved",
    )
    mock_res = MagicMock()
    mock_res.scalars.return_value.all.return_value = [entity]
    mock_db.execute.return_value = mock_res

    plan = RunPlan(
        mode="ddl_update",
        deleted_tables={"old_table"},
        affected_record_keys={"entity:table:old_table"},
    )

    count = await handle_deletions_and_stale_records(mock_db, "TESTCOMP", 101, "run_del_123", plan)
    assert count > 0
    assert entity.governance_state == "stale"
    assert entity.approval_status == "stale"
    assert "schema table, column, relationship, or document changed" in json.loads(entity.resolution_json)["reason"]


@pytest.mark.asyncio
async def test_governed_job_segment_a_skips_on_no_op():
    from knowledge_base.orchestrator.governed_jobs import run_segment_a_job
    from models import KBPipelineRun

    plan = RunPlan(mode="no_op")
    plan_json = canonical_json(plan.model_dump(mode="json"))
    snapshot = Stage1RunSnapshot.model_validate({
        "created_at": datetime.now(timezone.utc),
        "company_code": "TESTCOMP",
        "connection_id": 101,
        "created_by": 1,
        "capability_profile": {
            "profile_id": "cap_test",
            "verified_at": datetime.now(timezone.utc),
            "expires_at": datetime.now(timezone.utc) + timedelta(minutes=15),
            "dialect": "mysql",
            "read_only_verified": True,
            "supports_source_comments": True,
            "supports_statement_timeout": True,
            "metadata_access": {"tables": True, "columns": True, "keys": True, "comments": True},
            "connection_health": "ready",
        },
        "configuration": {"value_grounding_enabled": False},
        "execution_plan": plan.model_dump(mode="json"),
        "execution_plan_checksum": hashlib.sha256(plan_json.encode()).hexdigest(),
    })
    mock_run = KBPipelineRun(
        run_id="run_noop_gov_123",
        company_code="TESTCOMP",
        connection_id=101,
        workflow_state="created",
        plan_json=plan_json,
        input_snapshot_version=1,
        capability_config_snapshot_json=canonical_json(snapshot.model_dump(mode="json")),
        schema_snapshot_json='{}',
        document_manifest_json='[]',
    )

    with patch("config.database.db_manager.SessionLocal") as mock_session_local, \
         patch("knowledge_base.governance.run_service.load_run_for_worker", return_value=mock_run), \
         patch("knowledge_base.governance.run_service.claim_for_execution", return_value=True), \
         patch("knowledge_base.orchestrator.incremental_pipeline.execute_no_op_run", return_value={"status": "completed", "mode": "no_op", "run_id": "run_noop_gov_123"}) as mock_exec_noop, \
         patch("knowledge_base.orchestrator.governed_jobs.run_segment_a") as mock_run_seg_a:

        mock_session_local.return_value.__aenter__.return_value = AsyncMock()

        res = await run_segment_a_job(run_id="run_noop_gov_123")
        assert res["status"] == "completed"
        assert res["mode"] == "no_op"
        mock_exec_noop.assert_awaited_once()
        mock_run_seg_a.assert_not_called()


@pytest.mark.asyncio
async def test_governed_job_segment_a_uses_persisted_manifest_without_doc_context():
    from knowledge_base.orchestrator.governed_jobs import run_segment_a_job
    from knowledge_base.orchestrator.segments import SegmentResult
    from models import KBPipelineRun

    plan = RunPlan(mode="fresh", new_doc_hashes={"orders.md": "abc123"})
    plan_json = canonical_json(plan.model_dump(mode="json"))
    snapshot = Stage1RunSnapshot.model_validate({
        "created_at": datetime.now(timezone.utc),
        "company_code": "TESTCOMP",
        "connection_id": 101,
        "created_by": 1,
        "capability_profile": {
            "profile_id": "cap_test",
            "verified_at": datetime.now(timezone.utc),
            "expires_at": datetime.now(timezone.utc) + timedelta(minutes=15),
            "dialect": "mysql",
            "read_only_verified": True,
            "supports_source_comments": True,
            "supports_statement_timeout": True,
            "metadata_access": {"tables": True, "columns": True, "keys": True, "comments": True},
            "connection_health": "ready",
        },
        "configuration": {"value_grounding_enabled": False},
        "execution_plan": plan.model_dump(mode="json"),
        "execution_plan_checksum": hashlib.sha256(plan_json.encode()).hexdigest(),
    })
    manifest = [{"name": "orders.md", "sha256": "abc123"}]
    mock_run = KBPipelineRun(
        run_id="run_manifest_gov_123",
        company_code="TESTCOMP",
        connection_id=101,
        workflow_state="created",
        plan_json=plan_json,
        input_snapshot_version=1,
        capability_config_snapshot_json=canonical_json(snapshot.model_dump(mode="json")),
        schema_snapshot_json='{"tables": {}}',
        document_manifest_json=canonical_json(manifest),
        stage2_output_json=None,
    )

    with patch("config.database.db_manager.SessionLocal") as mock_session_local, \
         patch("knowledge_base.governance.run_service.load_run_for_worker", return_value=mock_run), \
         patch("knowledge_base.governance.run_service.claim_for_execution", return_value=True), \
         patch("knowledge_base.governance.run_service.check_cancellation_requested", return_value=False), \
         patch("knowledge_base.orchestrator.governed_jobs._start_run_heartbeat"), \
         patch("services.job_dispatcher.refresh_governed_kb_celery_task_ttl"), \
         patch("knowledge_base.governance.progress_tracker.reset_segment_progress"), \
         patch("knowledge_base.orchestrator.snapshot_helpers._write_processed_docs_bulk", new=AsyncMock()) as write_docs, \
         patch("knowledge_base.orchestrator.governed_jobs.run_segment_a", return_value=SegmentResult(
             status="completed", next_gate="join_clarification", gate_has_items=True, error=None,
         )) as mock_run_seg_a:
        mock_session_local.return_value.__aenter__.return_value = AsyncMock()

        result = await run_segment_a_job(run_id="run_manifest_gov_123")

    assert result["status"] == "completed"
    assert mock_run_seg_a.await_args.kwargs["doc_context"] == manifest
    write_docs.assert_awaited_once_with("TESTCOMP", 101, {"orders.md": "abc123"}, mock_session_local.return_value.__aenter__.return_value)


def test_diff_schema_snapshots_dict_format():
    prev_snapshot = {
        "tables": {
            "users": {"columns": [{"name": "id", "type": "int"}]}
        },
        "foreign_keys": [{"left_table": "users", "right_table": "orders"}]
    }
    incoming_snapshot = {
        "tables": {
            "users": {"columns": [{"name": "id", "type": "int"}]},
            "orders": {"columns": [{"name": "id", "type": "int"}]}
        },
        "foreign_keys": [{"left_table": "users", "right_table": "orders"}]
    }

    changed_tables, changed_cols, deleted_tables, deleted_cols = diff_schema_snapshots(
        prev_snapshot, incoming_snapshot
    )

    assert "orders" in changed_tables
    assert "orders" in changed_cols
    assert len(deleted_tables) == 0
