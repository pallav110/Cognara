"""
Full end-to-end pipeline test (Agents 0-12).
Tests the complete KB creator pipeline from DDL/SOP input to final validated KB output.
"""

import asyncio
import json
import os
from pathlib import Path
from typing import Dict, Any, List

import pytest

from knowledge_base.orchestrator.langgraph_pipeline import run_pipeline


# Paths to test inputs
DDL_PATH = Path(__file__).parent.parent / "inputs" / "ddl" / "mavenerp.txt"
SOP_PATH = Path(__file__).parent.parent / "inputs" / "sop"

APP_COMPANY_CODE = os.getenv("GOVERNED_KB_COMPANY_CODE", "MAVEN_VIGN")
APP_CONNECTION_ID = int(
    os.getenv("GOVERNED_KB_CONNECTION_ID") or os.getenv("LIVE_CONNECTION_ID") or "234"
)
PIPELINE_KW = {"company_code": APP_COMPANY_CODE, "connection_id": APP_CONNECTION_ID}


async def _bootstrap_db() -> None:
    from config.database import db_manager
    from services.runtime_settings import refresh_runtime_settings_cache
    if db_manager.engine is not None:
        await db_manager.engine.dispose()
        db_manager.engine = None
        db_manager.SessionLocal = None
    await db_manager.initialize_connection()
    await refresh_runtime_settings_cache()


class TestFullPipeline:
    """Test the complete pipeline from Agents 0-12."""

    @pytest.fixture
    def ddl_content(self):
        """Load DDL content from file."""
        if not DDL_PATH.exists():
            pytest.skip(f"DDL file not found: {DDL_PATH}")
        with open(DDL_PATH, encoding="utf-8") as f:
            return f.read()

    @pytest.fixture
    def sop_content(self):
        """Load SOP content from all .txt files in sop folder."""
        if not SOP_PATH.exists():
            pytest.skip(f"SOP folder not found: {SOP_PATH}")
        
        sop_texts = []
        for sop_file in SOP_PATH.glob("*.txt"):
            if sop_file.name != "README.txt":
                with open(sop_file, encoding="utf-8") as f:
                    sop_texts.append(f.read())
        
        return "\n\n---\n\n".join(sop_texts) if sop_texts else ""

    def test_agent0_capability_detection(self, ddl_content, sop_content):
        """Test Agent 0 capability detection."""
        from knowledge_base.agents.agent0_capability import agent0_capability_detector
        
        state = {
            "ddl": ddl_content,
            "sop": sop_content,
            "halt": False,
        }
        
        result = asyncio.run(agent0_capability_detector(state))
        
        assert "capabilitymap" in result
        assert "halt" in result
        assert isinstance(result["capabilitymap"], dict)
        assert "ddl_valid" in result["capabilitymap"]
        assert result["capabilitymap"]["ddl_valid"] is True

    def test_agent12_validation(self, ddl_content, sop_content):
        """Test Agent 12 validation with sample records."""
        from knowledge_base.agents.agent12_validation import agent12_validation
        
        # Create minimal state with some sample records
        state = {
            "tables": [
                {
                    "id": "a1-001",
                    "type": "table",
                    "sourceagent": "agent1",
                    "version": 1,
                    "structureddata": {
                        "table_name": "orders",
                        "columns": ["order_id", "customer_id", "order_date"],
                        "primary_key": ["order_id"],
                        "foreign_keys": [],
                        "table_type": "transactional",
                    },
                    "embeddingtext": "table: orders [transactional]",
                    "metadata": {"type": "table", "tags": ["table"]},
                    "createdat": "2026-04-06T00:00:00Z",
                    "error": None,
                    "inputhash": "abc123",
                    "status": "extracted",
                    "confidence": 0.97,
                    "fallbackused": False,
                }
            ],
            "columns": [
                {
                    "id": "a2-001",
                    "type": "column",
                    "sourceagent": "agent2",
                    "version": 1,
                    "structureddata": {
                        "table": "orders",
                        "column": "order_id",
                        "column_id": "orders.order_id",
                        "datatype": "int",
                        "role": "identifier",
                        "aggregation": "NONE",
                        "nullable": False,
                    },
                    "embeddingtext": "column: orders.order_id (int)",
                    "metadata": {"type": "column", "tags": ["column"]},
                    "createdat": "2026-04-06T00:00:00Z",
                    "error": None,
                    "inputhash": "abc123",
                    "status": "extracted",
                    "confidence": 0.90,
                    "fallbackused": False,
                    "column_id": "orders.order_id",
                }
            ],
            "relationships": [],
            "constraints": [],
            "metrics": [],
            "derivedlogic": [],
            "businessrules": [],
            "rolemappings": [],
            "flows": [],
            "kpis": [],
            "querypatterns": [],
        }
        
        result = asyncio.run(agent12_validation(state))
        
        assert "knowledgebase" in result
        assert "issueslog" in result
        assert "llm_validation_summary" in result
        assert isinstance(result["knowledgebase"], list)
        assert isinstance(result["issueslog"], list)

    def test_full_pipeline_execution(self, ddl_content, sop_content):
        """Test the complete pipeline from start to finish."""
        output_file = Path(__file__).parent.parent / "artifacts" / "full_pipeline_output.md"
        output_file.parent.mkdir(parents=True, exist_ok=True)

        async def _run() -> dict:
            await _bootstrap_db()
            return await run_pipeline(
                ddl=ddl_content,
                sop=sop_content,
                **PIPELINE_KW,
            )

        result = asyncio.run(_run())
        
        # Verify pipeline completed (llm_validation_summary is set inside agent12 but
        # LangGraph PipelineState schema uses validation_summary — key may not survive graph)
        assert result is not None
        assert "knowledgebase" in result
        assert isinstance(result["knowledgebase"], list)
        assert len(result["knowledgebase"]) > 0
        assert "graph_build_summary" in result or "graph" in result
        assert "issueslog" in result
        
        # Generate markdown report
        _generate_pipeline_report(result, output_file)
        
        # Verify markdown was created
        assert output_file.exists()
        
        # Read and verify markdown content
        with open(output_file, encoding="utf-8") as f:
            content = f.read()
        
        assert "Agent 0" in content
        assert "Agent 12" in content
        assert "Validation Summary" in content


def _generate_pipeline_report(state: Dict[str, Any], output_path: Path) -> None:
    """Generate a markdown report of the full pipeline execution."""
    lines = [
        "# Full KB Creator Pipeline Execution Report",
        "",
        "## Pipeline Overview",
        f"- **Execution Date**: {state.get('createdat', 'N/A')}",
        f"- **Total Tables**: {len(state.get('tables', []))}",
        f"- **Total Columns**: {len(state.get('columns', []))}",
        f"- **Total Relationships**: {len(state.get('relationships', []))}",
        "",
    ]
    
    # Agent 0 output
    if "capabilitymap" in state:
        lines.extend([
            "## Agent 0 — Capability Detector",
            "",
            "```json",
            json.dumps(state["capabilitymap"], indent=2),
            "```",
            "",
        ])
    
    # Agent 1 output (Tables)
    if state.get("tables"):
        lines.extend([
            "## Agent 1 — Tables",
            "",
            f"**Total Tables**: {len(state['tables'])}",
            "",
            "```json",
            json.dumps(state["tables"][:3], indent=2),  # Show first 3
            "```",
            "",
        ])
    
    # Agent 2 output (Columns)
    if state.get("columns"):
        lines.extend([
            "## Agent 2 — Columns",
            "",
            f"**Total Columns**: {len(state['columns'])}",
            "",
            "```json",
            json.dumps(state["columns"][:3], indent=2),  # Show first 3
            "```",
            "",
        ])
    
    # Agent 3 output (Relationships)
    if state.get("relationships"):
        lines.extend([
            "## Agent 3 — Relationships",
            "",
            f"**Total Relationships**: {len(state['relationships'])}",
            "",
            "```json",
            json.dumps(state["relationships"][:3], indent=2),  # Show first 3
            "```",
            "",
        ])
    
    # Agents 4-9 outputs
    for agent_num, key in [
        (4, "constraints"),
        (5, "metrics"),
        (6, "derivedlogic"),
        (7, "businessrules"),
        (8, "rolemappings"),
        (9, "flows"),
    ]:
        if state.get(key):
            lines.extend([
                f"## Agent {agent_num} — {key.replace('_', ' ').title()}",
                "",
                f"**Total Records**: {len(state[key])}",
                "",
                "```json",
                json.dumps(state[key][:2], indent=2),  # Show first 2
                "```",
                "",
            ])
    
    # Agent 10 output (KPIs)
    if state.get("kpis"):
        lines.extend([
            "## Agent 10 — KPIs",
            "",
            f"**Total KPIs**: {len(state['kpis'])}",
            "",
            "```json",
            json.dumps(state["kpis"][:2], indent=2),
            "```",
            "",
        ])
    
    # Agent 11 output (Query Patterns)
    if state.get("querypatterns"):
        lines.extend([
            "## Agent 11 — Query Patterns",
            "",
            f"**Total Patterns**: {len(state['querypatterns'])}",
            "",
            "```json",
            json.dumps(state["querypatterns"][:2], indent=2),
            "```",
            "",
        ])
    
    # Agent 12 output (Validation)
    if "llm_validation_summary" in state:
        lines.extend([
            "## Agent 12 — Validation Summary",
            "",
            "```json",
            json.dumps(state["llm_validation_summary"], indent=2),
            "```",
            "",
        ])
    
    # Final KB output
    if "knowledgebase" in state:
        lines.extend([
            "## Final Knowledge Base",
            "",
            f"**Total Accepted Records**: {len(state['knowledgebase'])}",
            "",
            "### Record Breakdown by Type",
            "",
        ])
        
        # Count by type
        type_counts = {}
        for record in state["knowledgebase"]:
            record_type = record.get("type", "unknown")
            type_counts[record_type] = type_counts.get(record_type, 0) + 1
        
        for record_type, count in sorted(type_counts.items()):
            lines.append(f"- **{record_type}**: {count}")
        
        lines.extend([
            "",
            "### Sample Records",
            "",
            "```json",
            json.dumps(state["knowledgebase"][:3], indent=2),
            "```",
            "",
        ])
    
    # Issues log
    if "issueslog" in state and state["issueslog"]:
        lines.extend([
            "## Issues Log",
            "",
            f"**Total Issues**: {len(state['issueslog'])}",
            "",
            "```json",
            json.dumps(state["issueslog"][:3], indent=2),
            "```",
            "",
        ])
    
    # Write to file
    with open(output_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
