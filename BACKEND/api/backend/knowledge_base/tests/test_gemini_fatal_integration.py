"""
Integration test: verify GeminiEmbeddingFatalError propagates correctly
to run_kb_pipeline_job's outer exception handler.

Test simulates:
1. KB pipeline runs successfully through agent 12
2. store_kb_records() called with Gemini failure
3. Exception propagates → outer handler sets status="failed"
"""
import asyncio
import pytest
from unittest.mock import AsyncMock, patch, MagicMock
from datetime import datetime


def _make_db_manager():
    """Build a db_manager mock whose SessionLocal yields a working async session."""
    mock_session = AsyncMock()
    mock_session.rollback = AsyncMock()
    mock_session.commit = AsyncMock()
    mock_session.close = AsyncMock()

    async_cm = MagicMock()
    async_cm.__aenter__ = AsyncMock(return_value=mock_session)
    async_cm.__aexit__ = AsyncMock(return_value=False)

    mock_mgr = MagicMock()
    mock_mgr.SessionLocal = MagicMock(return_value=async_cm)
    mock_mgr.initialize_connection = AsyncMock()
    return mock_mgr, mock_session


@pytest.fixture
def mock_db_manager():
    """Mock DB manager for pipeline job."""
    mock_mgr, _ = _make_db_manager()
    return mock_mgr


def test_gemini_fatal_error_sets_status_failed(mock_db_manager):
    """
    When store_kb_records raises GeminiEmbeddingFatalError,
    run_kb_pipeline_job's outer except handler should set status="failed".
    """
    from knowledge_base.storage.qdrant_kb_store import GeminiEmbeddingFatalError

    call_log = {
        "upsert_called": False,
        "status_written": None,
        "sse_event_published": False,
    }

    async def _run_test():
        # Import inside async to avoid import issues
        from services.background_job_handlers import run_kb_pipeline_job
        from knowledge_base.orchestrator.run_smart_pipeline import run_smart_pipeline

        # Mock run_smart_pipeline to return success
        async def _mock_pipeline(*args, **kwargs):
            return {
                "halt": False,
                "tables": [],
                "columns": [],
                "relationships": [],
                "metrics": [],
                "kpis": [],
                "knowledgebase": [
                    {
                        "id": "test_rec_1",
                        "type": "table",
                        "embeddingtext": "test table",
                        "metadata": {},
                    }
                ],
                "issueslog": [],
            }

        # Mock store_kb_records to raise GeminiEmbeddingFatalError
        async def _mock_store_fails(*args, **kwargs):
            raise GeminiEmbeddingFatalError(
                "Gemini embedding failed after all retries: 429 RESOURCE_EXHAUSTED"
            )

        # Mock DB operations
        async def _mock_upsert_progress(db, company, conn_id, **kwargs):
            call_log["status_written"] = kwargs.get("status")

        async def _mock_publish_event(redis_client, company_code, evt):
            if evt.get("event") == "error":
                call_log["sse_event_published"] = True

        mock_redis = MagicMock()
        mock_redis.redis_client = AsyncMock()

        with patch("services.background_job_handlers.db_manager", mock_db_manager):
            with patch("services.background_job_handlers.redis_manager", mock_redis):
                with patch("knowledge_base.orchestrator.run_smart_pipeline.run_smart_pipeline", side_effect=_mock_pipeline):
                    with patch("knowledge_base.storage.qdrant_kb_store.store_kb_records", side_effect=_mock_store_fails):
                        with patch("knowledge_base.storage.artifact_store.upsert_pipeline_progress", side_effect=_mock_upsert_progress):
                            with patch("knowledge_base.storage.artifact_store.upsert_kb_artifact", new=AsyncMock()):
                                with patch("services.kb_pipeline_pubsub.publish_kb_event", side_effect=_mock_publish_event):
                                    with patch("services.background_job_handlers.refresh_runtime_settings_cache", new=AsyncMock()):
                                        with patch("knowledge_base.kb_logger.get_kb_run_logger"):
                                            with patch("knowledge_base.kb_logger.close_kb_run_logger"):
                                                try:
                                                    result = await run_kb_pipeline_job(
                                                        company_code="TEST001",
                                                        user_id=1,
                                                        connection_id=1,
                                                        ddl_content="CREATE TABLE test (id INT)",
                                                        sop_content="",
                                                    )
                                                    # Exception should be re-raised, so we shouldn't reach here
                                                    pytest.fail("Expected GeminiEmbeddingFatalError to propagate")
                                                except GeminiEmbeddingFatalError:
                                                    # Expected: exception propagated
                                                    pass

    asyncio.run(_run_test())

    # Verify outer handler set status="failed"
    assert call_log["status_written"] == "failed", f"Expected status='failed', got {call_log['status_written']}"
    assert call_log["sse_event_published"], "Expected error SSE event to be published"


def test_non_fatal_qdrant_error_continues():
    """
    When store_sql_records raises a non-Gemini error (e.g., Qdrant timeout),
    the inner except handler should catch it and continue (status="complete").
    """
    call_log = {
        "status_written": None,
    }

    async def _run_test():
        from services.background_job_handlers import run_kb_pipeline_job

        async def _mock_pipeline(*args, **kwargs):
            return {
                "halt": False,
                "tables": [],
                "columns": [],
                "relationships": [],
                "metrics": [],
                "kpis": [],
                "knowledgebase": [{"id": "rec_1", "type": "table", "embeddingtext": "x"}],
                "issueslog": [],
            }

        async def _mock_store_qdrant_timeout(*args, **kwargs):
            raise TimeoutError("Qdrant connection timeout")

        async def _mock_upsert_progress(db, company, conn_id, **kwargs):
            call_log["status_written"] = kwargs.get("status")

        mock_mgr, _ = _make_db_manager()
        mock_redis = MagicMock()
        mock_redis.redis_client = AsyncMock()

        with patch("services.background_job_handlers.db_manager", mock_mgr):
            with patch("services.background_job_handlers.redis_manager", mock_redis):
                with patch("services.feedback_graph.reconcile_feedback_joins_after_rebuild", new=AsyncMock()):
                    with patch("knowledge_base.orchestrator.run_smart_pipeline.run_smart_pipeline", side_effect=_mock_pipeline):
                        with patch("knowledge_base.storage.qdrant_kb_store.store_kb_records", side_effect=_mock_store_qdrant_timeout):
                            with patch("knowledge_base.storage.artifact_store.upsert_pipeline_progress", side_effect=_mock_upsert_progress):
                                with patch("knowledge_base.storage.artifact_store.upsert_kb_artifact", new=AsyncMock()):
                                    with patch("services.kb_pipeline_pubsub.publish_kb_event"):
                                        with patch("services.background_job_handlers.refresh_runtime_settings_cache", new=AsyncMock()):
                                            with patch("knowledge_base.kb_logger.get_kb_run_logger"):
                                                with patch("knowledge_base.kb_logger.close_kb_run_logger"):
                                                    result = await run_kb_pipeline_job(
                                                        company_code="TEST001",
                                                        user_id=1,
                                                        connection_id=1,
                                                        ddl_content="CREATE TABLE test (id INT)",
                                                        sop_content="",
                                                    )
                                                    # Should complete despite Qdrant error
                                                    assert result["status"] == "completed"

    asyncio.run(_run_test())

    # Verify inner handler caught error and execution continued
    assert call_log["status_written"] == "complete", f"Expected status='complete', got {call_log['status_written']}"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
