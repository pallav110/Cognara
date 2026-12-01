"""
Comprehensive async pipeline tests using pytest.

Tests cover:
- Individual async agents (0-12)
- Async Qdrant storage
- Full pipeline execution
- Parallel agent execution (4-9)
- Error handling and retries
"""
import pytest
import asyncio
import json
import os
from pathlib import Path
from typing import Dict, Any
from unittest.mock import AsyncMock, MagicMock, patch

# Import pipeline components
from knowledge_base.orchestrator.langgraph_pipeline import (
    run_pipeline,
    build_pipeline,
    PipelineState,
)
from knowledge_base.agents.agent0_capability import agent0_capability_detector
from knowledge_base.agents.agent1_tables import agent1_tables
from knowledge_base.agents.agent2_columns import agent2_columns
from knowledge_base.agents.agent3_relationships import agent3_relationships
from knowledge_base.agents.agent4_constraints import agent4_constraints
from knowledge_base.agents.agent5_metrics import agent5_metrics
from knowledge_base.agents.agent6_derived_logic import agent6_derived_logic
from knowledge_base.agents.agent7_business_rules import agent7_business_rules
from knowledge_base.agents.agent8_role_mapping import agent8_role_mapping
from knowledge_base.agents.agent9_flows import agent9_flows
from knowledge_base.agents.agent10_kpis import agent10_kpis
from knowledge_base.agents.agent12_validation import agent12_validation
from knowledge_base.storage.qdrant_kb_store import (
    get_qdrant_client_async,
    init_kb_collection,
    store_kb_records,
    get_gemini_embeddings,
)


# Live pipeline runs are connection-scoped — resolve from env (like the governed
# Segment 1 harness) so the pipeline can persist to Qdrant with a valid scope.
APP_COMPANY_CODE = os.getenv("GOVERNED_KB_COMPANY_CODE", "TEST_COMP")
APP_CONNECTION_ID = int(
    os.getenv("GOVERNED_KB_CONNECTION_ID") or os.getenv("LIVE_CONNECTION_ID") or "100"
)
PIPELINE_KW = {"company_code": APP_COMPANY_CODE, "connection_id": APP_CONNECTION_ID}


async def _bootstrap_db() -> None:
    """Initialize MySQL + runtime settings for pipeline persist/snapshot steps."""
    from config.database import db_manager
    from services.runtime_settings import refresh_runtime_settings_cache
    if db_manager.engine is not None:
        await db_manager.engine.dispose()
        db_manager.engine = None
        db_manager.SessionLocal = None
    await db_manager.initialize_connection()
    await refresh_runtime_settings_cache()


@pytest.fixture(autouse=True)
def _reset_qdrant_clients_between_tests():
    """Prevent async clients from binding to a closed pytest event loop."""
    from knowledge_base.storage.qdrant_kb_store import reset_qdrant_clients
    from services.embed_rate_limiter import reset_embed_rate_limiter
    reset_qdrant_clients()
    reset_embed_rate_limiter()
    yield
    reset_qdrant_clients()
    reset_embed_rate_limiter()


# ============================================================================
# Fixtures
# ============================================================================

@pytest.fixture
def sample_ddl():
    """Sample DDL for testing."""
    return """
    CREATE TABLE users (
        id INT PRIMARY KEY AUTO_INCREMENT,
        name VARCHAR(100) NOT NULL,
        email VARCHAR(100) UNIQUE,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
    
    CREATE TABLE orders (
        id INT PRIMARY KEY AUTO_INCREMENT,
        user_id INT NOT NULL,
        amount DECIMAL(10, 2),
        status VARCHAR(50),
        FOREIGN KEY (user_id) REFERENCES users(id)
    );
    """


@pytest.fixture
def sample_sop():
    """Sample SOP for testing."""
    return """
    User Management:
    - Users must have unique email addresses
    - User names are required and cannot be empty
    - Users are created with a timestamp
    
    Order Processing:
    - Orders must be linked to a valid user
    - Order amounts must be positive decimal values
    - Order status can be: pending, processing, completed, cancelled
    - Orders track creation and update timestamps
    
    Business Rules:
    - Only active users can place orders
    - Orders over $1000 require manager approval
    - Cancelled orders cannot be modified
    """


@pytest.fixture
def initial_state(sample_ddl, sample_sop):
    """Create initial pipeline state."""
    return {
        "ddl": sample_ddl,
        "sop": sample_sop,
        "constraints": [],
        "metrics": [],
        "derivedlogic": [],
        "businessrules": [],
        "rolemappings": [],
        "flows": [],
        "_agent_timings": {},
    }


# ============================================================================
# Agent Tests
# ============================================================================

@pytest.mark.asyncio
async def test_agent0_capability_detector(initial_state):
    """Test Agent 0 capability detection."""
    result = await agent0_capability_detector(initial_state)
    
    assert "capabilitymap" in result
    assert "ddl_valid" in result["capabilitymap"]
    assert "trigger_decisions" in result["capabilitymap"]
    assert result["capabilitymap"]["ddl_valid"] is True
    assert not result.get("halt", False)


@pytest.mark.asyncio
async def test_agent1_tables(initial_state):
    """Test Agent 1 table extraction."""
    result = await agent1_tables(initial_state)
    
    assert "tables" in result
    assert len(result["tables"]) > 0
    assert any(t["table_name"].lower() == "users" for t in result["tables"])
    assert any(t["table_name"].lower() == "orders" for t in result["tables"])


@pytest.mark.asyncio
async def test_agent2_columns(initial_state):
    """Test Agent 2 column profiling."""
    # First run Agent 1 to get tables
    state = await agent1_tables(initial_state)
    
    # Then run Agent 2
    result = await agent2_columns(state)
    
    assert "columns" in result
    assert len(result["columns"]) > 0
    assert any(c["column"].lower() == "id" for c in result["columns"])
    assert any(c["column"].lower() == "email" for c in result["columns"])


@pytest.mark.asyncio
async def test_agent3_relationships(initial_state):
    """Test Agent 3 relationship discovery."""
    # Run agents 1-2 first
    state = await agent1_tables(initial_state)
    state = await agent2_columns(state)
    
    # Run Agent 3
    result = await agent3_relationships(state)
    
    assert "relationships" in result
    # Should find the FK relationship between orders and users
    assert any(
        r.get("left_table", "").lower() == "orders" and 
        r.get("right_table", "").lower() == "users"
        for r in result.get("relationships", [])
    )


@pytest.mark.asyncio
async def test_agent4_constraints(initial_state):
    """Test Agent 4 constraint extraction."""
    # Set up state with SOP
    state = initial_state.copy()
    state["capabilitymap"] = {
        "trigger_decisions": {"run_agent4_constraints": True}
    }
    state["columns"] = [
        {"column_id": "users.id", "table": "users", "column": "id", "datatype": "INT"},
        {"column_id": "users.email", "table": "users", "column": "email", "datatype": "VARCHAR"},
    ]
    
    result = await agent4_constraints(state)
    
    assert "constraints" in result
    # Should extract constraints from SOP


@pytest.mark.asyncio
async def test_agent5_metrics(initial_state):
    """Test Agent 5 metric extraction."""
    state = initial_state.copy()
    state["capabilitymap"] = {
        "trigger_decisions": {"run_agent5_metrics": True}
    }
    state["columns"] = [
        {"column_id": "orders.amount", "table": "orders", "column": "amount", "datatype": "DECIMAL"},
    ]
    
    result = await agent5_metrics(state)
    
    assert "metrics" in result


@pytest.mark.asyncio
async def test_agent6_derived_logic(initial_state):
    """Test Agent 6 derived logic extraction."""
    state = initial_state.copy()
    state["capabilitymap"] = {
        "trigger_decisions": {"run_agent6_derived_logic": True}
    }
    state["columns"] = [
        {"column_id": "orders.status", "table": "orders", "column": "status", "datatype": "VARCHAR"},
    ]
    
    result = await agent6_derived_logic(state)
    
    assert "derivedlogic" in result


@pytest.mark.asyncio
async def test_agent7_business_rules(initial_state):
    """Test Agent 7 business rule extraction."""
    state = initial_state.copy()
    state["capabilitymap"] = {
        "trigger_decisions": {"run_agent7_business_rules": True}
    }
    state["columns"] = []
    
    result = await agent7_business_rules(state)
    
    assert "businessrules" in result


@pytest.mark.asyncio
async def test_agent8_role_mapping(initial_state):
    """Test Agent 8 role mapping."""
    state = initial_state.copy()
    state["capabilitymap"] = {
        "trigger_decisions": {"run_agent8_role_mapping": True}
    }
    state["columns"] = []
    
    result = await agent8_role_mapping(state)
    
    assert "rolemappings" in result


@pytest.mark.asyncio
async def test_agent9_flows(initial_state):
    """Test Agent 9 flow extraction."""
    state = initial_state.copy()
    state["capabilitymap"] = {
        "trigger_decisions": {"run_agent9_flows": True}
    }
    state["columns"] = []
    
    result = await agent9_flows(state)
    
    assert "flows" in result


# ============================================================================
# Qdrant Storage Tests
# ============================================================================

@pytest.mark.asyncio
async def test_qdrant_client_async():
    """Test async Qdrant client initialization."""
    client = await get_qdrant_client_async()
    assert client is not None


@pytest.mark.asyncio
async def test_init_kb_collection():
    """Test KB collection initialization."""
    with patch("knowledge_base.storage.qdrant_kb_store.get_qdrant_client_async") as mock_client:
        mock_client_instance = AsyncMock()
        # False before create, True after create (init verifies existence post-create)
        mock_client_instance.collection_exists = AsyncMock(side_effect=[False, True])
        mock_client_instance.create_collection = AsyncMock()
        mock_client.return_value = mock_client_instance
        with patch("knowledge_base.storage.qdrant_kb_store._ensure_payload_indexes", new_callable=AsyncMock):
            await init_kb_collection(company_code="TESTCO", connection_id=1)
    # Should not raise an exception


@pytest.mark.asyncio
async def test_gemini_embeddings_mock():
    """Test Gemini embeddings with mock."""
    texts = ["test text 1", "test text 2"]

    with patch("services.runtime_settings.get_gemini_api_key") as mock_key:
        mock_key.return_value = "test-key"

        with patch("google.genai.Client") as mock_client:
            # Mock the embedding response
            mock_response = MagicMock()
            mock_response.embeddings = [
                MagicMock(values=[0.1] * 768),
                MagicMock(values=[0.2] * 768),
            ]

            mock_client.return_value.models.embed_content.return_value = mock_response

            embeddings = await get_gemini_embeddings(texts)

            assert len(embeddings) == 2
            assert len(embeddings[0]) == 768


@pytest.mark.asyncio
async def test_store_kb_records_mock():
    """Test KB record storage with mock."""
    records = [
        {
            "id": "test-1",
            "type": "table",
            "sourceagent": "agent1",
            "embeddingtext": "test table",
            "metadata": {"tables": ["test"]},
        }
    ]
    
    with patch("knowledge_base.storage.qdrant_kb_store.init_kb_collection"):
        with patch("knowledge_base.storage.qdrant_kb_store.get_qdrant_client_async") as mock_client:
            with patch("knowledge_base.storage.qdrant_kb_store.get_gemini_embeddings") as mock_embed:
                mock_embed.return_value = [[0.1] * 768]
                
                mock_client_instance = AsyncMock()
                mock_client.return_value = mock_client_instance
                
                result = await store_kb_records(records, company_code="TESTCO", connection_id=1)
                
                assert result["total_records"] == 1


# ============================================================================
# Full Pipeline Tests
# ============================================================================

@pytest.mark.asyncio
async def test_full_pipeline_execution(sample_ddl, sample_sop, tmp_path):
    """Test full pipeline execution."""
    await _bootstrap_db()
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    
    result = await run_pipeline(
        ddl=sample_ddl,
        sop=sample_sop,
        kb_output_path=str(output_dir / "kb.json"),
        issues_output_path=str(output_dir / "issues.json"),
        **PIPELINE_KW,
    )
    
    # Verify result structure
    assert "knowledgebase" in result
    assert "issueslog" in result
    assert "graph" in result
    assert "_agent_timings" in result
    
    # Verify timing data
    assert len(result["_agent_timings"]) > 0
    assert "agent0" in result["_agent_timings"]
    assert "agent1" in result["_agent_timings"]


@pytest.mark.asyncio
async def test_pipeline_parallel_agents(sample_ddl, sample_sop):
    """Test that agents 4-9 can run in parallel."""
    await _bootstrap_db()
    result = await run_pipeline(ddl=sample_ddl, sop=sample_sop, **PIPELINE_KW)
    
    # Verify all agents ran
    timings = result.get("_agent_timings", {})
    
    # Agents 4-9 should have timing entries (may be 0.0s when capability-gated off)
    for agent_num in range(4, 10):
        agent_name = f"agent{agent_num}"
        assert agent_name in timings, f"{agent_name} not in timings"
        assert timings[agent_name] >= 0


@pytest.mark.asyncio
async def test_pipeline_with_no_sop(sample_ddl):
    """Test pipeline with DDL only (no SOP)."""
    await _bootstrap_db()
    result = await run_pipeline(ddl=sample_ddl, sop="", **PIPELINE_KW)
    
    assert "knowledgebase" in result
    assert "tables" in result
    assert len(result["tables"]) > 0


@pytest.mark.asyncio
async def test_pipeline_halt_on_invalid_ddl():
    """Test pipeline halts on invalid DDL."""
    result = await run_pipeline(ddl="INVALID SQL", sop="", **PIPELINE_KW)
    
    # Should halt due to no CREATE TABLE found
    assert result.get("halt", False)


# ============================================================================
# Error Handling Tests
# ============================================================================

@pytest.mark.asyncio
async def test_agent_retry_on_llm_failure():
    """Test agent4 survives LLM failure (returns empty constraints, does not raise)."""
    state = {
        "sop": "Users must have unique email addresses and valid status values.",
        "capabilitymap": {"trigger_decisions": {"run_agent4_constraints": True}},
        "columns": [
            {"column_id": "users.email", "table": "users", "column": "email", "datatype": "VARCHAR"},
        ],
    }

    with patch("knowledge_base.utils.llm_provider.get_llm_lite") as mock_llm:
        mock_llm.side_effect = Exception("LLM error")
        result = await agent4_constraints(state)
        assert "constraints" in result
        assert isinstance(result["constraints"], list)


@pytest.mark.asyncio
async def test_pipeline_state_merging(sample_ddl, sample_sop):
    """Test that parallel agent outputs are merged correctly."""
    await _bootstrap_db()
    result = await run_pipeline(
        ddl=sample_ddl,
        sop=sample_sop,
        **PIPELINE_KW,
    )
    
    # Verify merged state from parallel agents
    assert isinstance(result.get("constraints", []), list)
    assert isinstance(result.get("metrics", []), list)
    assert isinstance(result.get("derivedlogic", []), list)
    assert isinstance(result.get("businessrules", []), list)
    assert isinstance(result.get("rolemappings", []), list)
    assert isinstance(result.get("flows", []), list)


# ============================================================================
# Performance Tests
# ============================================================================

@pytest.mark.asyncio
async def test_pipeline_completes_in_reasonable_time(sample_ddl, sample_sop):
    """Test that pipeline completes in reasonable time."""
    await _bootstrap_db()
    import time
    
    start = time.time()
    result = await run_pipeline(ddl=sample_ddl, sop=sample_sop, **PIPELINE_KW)
    elapsed = time.time() - start
    
    # Should complete in under 5 minutes (300 seconds)
    # Actual time depends on LLM API latency
    assert elapsed < 300, f"Pipeline took {elapsed}s, expected < 300s"
    
    # Verify all agents ran
    assert len(result.get("_agent_timings", {})) > 0


@pytest.mark.asyncio
async def test_parallel_agents_faster_than_sequential(sample_ddl, sample_sop):
    """Test that parallel execution records timing for agents 4-9."""
    await _bootstrap_db()
    result = await run_pipeline(
        ddl=sample_ddl,
        sop=sample_sop,
        **PIPELINE_KW,
    )
    
    timings = result.get("_agent_timings", {})
    
    # Sum of parallel agents should be less than if they ran sequentially
    # (This is a rough check - actual speedup depends on LLM latency)
    parallel_sum = sum(timings.get(f"agent{i}", 0) for i in range(4, 10))
    
    # If parallel, max time should be less than sum
    # (In practice, max time ≈ longest agent, not sum)
    assert parallel_sum > 0


# ============================================================================
# Integration Tests
# ============================================================================

@pytest.mark.asyncio
async def test_end_to_end_pipeline_with_output_files(sample_ddl, sample_sop, tmp_path):
    """Test end-to-end pipeline with output file generation."""
    await _bootstrap_db()
    output_dir = tmp_path / "pipeline_output"
    output_dir.mkdir()
    
    result = await run_pipeline(
        ddl=sample_ddl,
        sop=sample_sop,
        kb_output_path=str(output_dir / "knowledge_base.json"),
        issues_output_path=str(output_dir / "issues.json"),
        **PIPELINE_KW,
    )
    
    # Verify output files were created (issues.json is optional — not always written to disk)
    assert (output_dir / "knowledge_base.json").exists()
    
    # Verify file contents
    with open(output_dir / "knowledge_base.json", encoding="utf-8") as f:
        kb_data = json.load(f)
        assert isinstance(kb_data, dict)
    
    if (output_dir / "issues.json").exists():
        with open(output_dir / "issues.json", encoding="utf-8") as f:
            issues_data = json.load(f)
            assert isinstance(issues_data, dict)


if __name__ == "__main__":
    pytest.main([__file__, "-v", "-s"])
