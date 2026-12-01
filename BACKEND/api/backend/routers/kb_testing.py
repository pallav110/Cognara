"""
KB Agent Testing Router

Individual agent test endpoints for debugging each stage of the KB pipeline.

These used to be reachable with no authentication at all. They run the
pipeline against real databases and expose the results, so an anonymous
caller could both read company data and drive work on the server. They now
require an admin session, like the rest of the KB surface.
"""
from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path

from typing import Optional

from fastapi import APIRouter, Depends, Query

from config.database import db_manager

logger = logging.getLogger(__name__)
from core.dependencies import require_admin

# Admin-only: these endpoints run pipeline stages and return the results.
router = APIRouter(
    prefix="/test",
    tags=["Testing"],
    dependencies=[Depends(require_admin)],
)

_KB_BASE = Path(__file__).parent.parent  # backend/


# ---------------------------------------------------------------------------
# Agent 0 — capability detection / pipeline gate
# ---------------------------------------------------------------------------

@router.get("/agent0")
async def test_agent0(
    ddl_file: str = Query(default="mavenerp.txt", description="DDL filename in inputs/ddl/"),
    sop_file: Optional[str] = Query(default=None, description="SOP filename in inputs/sop/ (omit for DDL-only)"),
):
    """
    Test Agent 0 (capability detection).
    Returns capabilitymap: ddl_valid, has_sop, sop_flags (bool), sop_chunk_count, trigger_decisions.
    """
    import time
    from knowledge_base.agents.agent0_capability import agent0_capability_detector

    try:
        ddl_path = _KB_BASE / "knowledge_base" / "inputs" / "ddl" / ddl_file
        if not ddl_path.exists():
            return {"error": f"DDL file not found at {ddl_path}"}

        ddl_content = ddl_path.read_text(encoding="utf-8")

        sop_content = ""
        if sop_file:
            sop_path = _KB_BASE / "knowledge_base" / "inputs" / "sop" / sop_file
            if sop_path.exists():
                sop_content = sop_path.read_text(encoding="utf-8")
            else:
                return {"error": f"SOP file not found at {sop_path}"}

        t0 = time.time()
        state = await agent0_capability_detector({"ddl": ddl_content, "sop": sop_content})
        elapsed = round(time.time() - t0, 2)

        cm = state.get("capabilitymap", {})
        td = cm.get("trigger_decisions", {})

        return {
            "status": "success" if not state.get("halt") else "halted",
            "error": state.get("error"),
            "elapsed_s": elapsed,
            "ddl_chars": len(ddl_content),
            "sop_chars": len(sop_content),
            "summary": {
                "halt":            state.get("halt", False),
                "ddl_valid":       cm.get("ddl_valid", False),
                "has_sop":         cm.get("has_sop", False),
                "sop_chunk_count": cm.get("sop_chunk_count", 0),
                "sop_flags":       cm.get("sop_flags", {}),
                "triggered_agents": [k for k, v in td.items() if v],
                "skipped_agents":   [k for k, v in td.items() if not v],
            },
            "capabilitymap": cm,
        }

    except Exception as e:
        logger.exception("Agent 0 test failed")
        return {
            "status": "error",
            "error": str(e),
            "traceback": str(e.__traceback__),
        }


# ---------------------------------------------------------------------------
# Agent 1 — table extraction
# ---------------------------------------------------------------------------

@router.get("/agent1")
async def test_agent1():
    """
    Test Agent 1 (table extraction) on mavenerp.txt DDL.
    Returns full Agent 1 output with universal KB record wrapper: id, type, sourceagent, version, structureddata, embeddingtext, metadata, createdat, error, inputhash, status, confidence, fallbackused.
    """
    import json
    from knowledge_base.agents.agent1_tables import agent1_tables

    try:
        ddl_path = _KB_BASE / "knowledge_base" / "inputs" / "ddl" / "mavenerp.txt"
        if not ddl_path.exists():
            return {"error": f"DDL file not found at {ddl_path}"}

        with open(ddl_path, "r") as f:
            ddl_content = f.read()

        state = {"ddl": ddl_content, "sop": ""}
        result_state = await agent1_tables(state)

        table_annotations = result_state.get("table_annotations", [])
        error = result_state.get("error")

        response = {
            "status": "success" if not error else "partial",
            "error": error,
            "summary": {
                "total_records": len(table_annotations),
                "records_with_embedding_text": len([a for a in table_annotations if a.get("embeddingtext")]),
                "records_with_metadata": len([a for a in table_annotations if a.get("metadata")]),
            },
            "table_annotations": table_annotations,
        }

        return response

    except Exception as e:
        logger.exception("Agent 1 test failed")
        return {
            "status": "error",
            "error": str(e),
            "traceback": str(e.__traceback__),
        }


# ---------------------------------------------------------------------------
# Agent 2 — column intelligence
# ---------------------------------------------------------------------------

@router.get("/agent2")
async def test_agent2():
    """
    Test Agent 2 (column intelligence) on mavenerp.txt DDL.
    Returns full Agent 2 output with universal KB record wrapper: id, type, sourceagent, version, structureddata, embeddingtext, metadata, createdat, error, inputhash, status, confidence, fallbackused.
    """
    import json
    from knowledge_base.agents.agent1_tables import agent1_tables
    from knowledge_base.agents.agent2_columns import agent2_columns

    try:
        ddl_path = _KB_BASE / "knowledge_base" / "inputs" / "ddl" / "mavenerp.txt"
        if not ddl_path.exists():
            return {"error": f"DDL file not found at {ddl_path}"}

        with open(ddl_path, "r") as f:
            ddl_content = f.read()

        state = {"ddl": ddl_content, "sop": ""}
        state = await agent1_tables(state)

        if state.get("error") and not state.get("tables"):
            return {"error": f"Agent 1 failed: {state.get('error')}"}

        result_state = await agent2_columns(state)

        column_annotations = result_state.get("column_annotations", [])
        error = result_state.get("error")

        response = {
            "status": "success" if not error else "partial",
            "error": error,
            "summary": {
                "total_records": len(column_annotations),
                "records_with_embedding_text": len([a for a in column_annotations if a.get("embeddingtext")]),
                "records_with_metadata": len([a for a in column_annotations if a.get("metadata")]),
                "role_breakdown": {
                    "identifiers": len([c for c in column_annotations if c.get("structureddata", {}).get("role") == "identifier"]),
                    "metrics": len([c for c in column_annotations if c.get("structureddata", {}).get("role") == "metric"]),
                    "temporal": len([c for c in column_annotations if c.get("structureddata", {}).get("role") == "temporal"]),
                    "regular": len([c for c in column_annotations if c.get("structureddata", {}).get("role") == "regular"]),
                },
            },
            "column_annotations": column_annotations,
        }

        return response

    except Exception as e:
        logger.exception("Agent 2 test failed")
        return {
            "status": "error",
            "error": str(e),
            "traceback": str(e.__traceback__),
        }


# ---------------------------------------------------------------------------
# Agent 3 — relationship discovery
# ---------------------------------------------------------------------------

@router.get("/agent3")
async def test_agent3():
    """
    Test Agent 3 (relationship discovery) on mavenerp.txt DDL.
    Returns full Agent 3 output with universal KB record wrapper: id, type, sourceagent, version, structureddata, embeddingtext, metadata, createdat, error, inputhash, status, confidence, fallbackused.
    """
    import json
    from knowledge_base.agents.agent1_tables import agent1_tables
    from knowledge_base.agents.agent2_columns import agent2_columns
    from knowledge_base.agents.agent3_relationships import agent3_relationships

    try:
        ddl_path = _KB_BASE / "knowledge_base" / "inputs" / "ddl" / "mavenerp.txt"
        if not ddl_path.exists():
            return {"error": f"DDL file not found at {ddl_path}"}

        with open(ddl_path, "r") as f:
            ddl_content = f.read()

        state = {"ddl": ddl_content, "sop": ""}
        state = await agent1_tables(state)

        if state.get("error") and not state.get("tables"):
            return {"error": f"Agent 1 failed: {state.get('error')}"}

        state = await agent2_columns(state)

        if state.get("error") and not state.get("columns"):
            return {"error": f"Agent 2 failed: {state.get('error')}"}

        result_state = await agent3_relationships(state)

        relationship_annotations = result_state.get("relationship_annotations", [])
        relationships_all = result_state.get("relationships_all", [])
        error = result_state.get("error")

        response = {
            "status": "success" if not error else "partial",
            "error": error,
            "summary": {
                "total_kb_records": len(relationship_annotations),
                "total_relationships": len(relationships_all),
                "records_with_embedding_text": len([a for a in relationship_annotations if a.get("embeddingtext")]),
                "records_with_metadata": len([a for a in relationship_annotations if a.get("metadata")]),
                "edge_type_breakdown": {
                    "fk": len([r for r in relationship_annotations if r.get("structureddata", {}).get("edgetype") == "FK"]),
                    "inferred": len([r for r in relationship_annotations if r.get("structureddata", {}).get("edgetype") == "INFERRED"]),
                    "semantic": len([r for r in relationship_annotations if r.get("structureddata", {}).get("edgetype") == "SEMANTIC"]),
                },
                "confidence_breakdown": {
                    "high": len([r for r in relationship_annotations if r.get("confidence", 0) >= 0.9]),
                    "medium": len([r for r in relationship_annotations if 0.7 <= r.get("confidence", 0) < 0.9]),
                    "low": len([r for r in relationship_annotations if r.get("confidence", 0) < 0.7]),
                },
            },
            "relationship_annotations": relationship_annotations,
        }

        return response

    except Exception as e:
        logger.exception("Agent 3 test failed")
        return {
            "status": "error",
            "error": str(e),
            "traceback": str(e.__traceback__),
        }


# ---------------------------------------------------------------------------
# Agent 3 + Graph Builder
# ---------------------------------------------------------------------------

@router.get("/agent3-graph")
async def test_agent3_graph():
    """
    Test NetworkX graph builder on Agent 3 output.
    Builds graph from validated relationships and returns diagnostics.
    """
    from knowledge_base.agents.agent1_tables import agent1_tables
    from knowledge_base.agents.agent2_columns import agent2_columns
    from knowledge_base.agents.agent3_relationships import agent3_relationships
    from knowledge_base.graph.build_graph import build_final_graph, get_graph_diagnostics

    try:
        ddl_path = _KB_BASE / "knowledge_base" / "inputs" / "ddl" / "mavenerp.txt"
        if not ddl_path.exists():
            return {"error": f"DDL file not found at {ddl_path}"}

        with open(ddl_path, "r") as f:
            ddl_content = f.read()

        state = {"ddl": ddl_content, "sop": ""}
        state = await agent1_tables(state)

        if state.get("error") and not state.get("tables"):
            return {"error": f"Agent 1 failed: {state.get('error')}"}

        state = await agent2_columns(state)

        if state.get("error") and not state.get("columns"):
            return {"error": f"Agent 2 failed: {state.get('error')}"}

        state = await agent3_relationships(state)

        if state.get("error"):
            return {"error": f"Agent 3 failed: {state.get('error')}"}

        relationships_all = state.get("relationships_all", [])
        graph = build_final_graph(relationships_all)

        diagnostics = get_graph_diagnostics(graph)

        response = {
            "status": "success",
            "graph_diagnostics": diagnostics,
            "sample_edges": [
                {
                    "left_table": edge.get("left_table"),
                    "left_column": edge.get("left_column"),
                    "right_table": edge.get("right_table"),
                    "right_column": edge.get("right_column"),
                    "join_sql": edge.get("join_sql"),
                    "edge_type": edge.get("edge_type"),
                    "weight": edge.get("weight"),
                    "confidence": edge.get("confidence"),
                }
                for _, _, edge in list(graph.edges(data=True))[:10]
            ],
        }

        return response

    except Exception as e:
        logger.exception("Graph builder test failed")
        return {
            "status": "error",
            "error": str(e),
        }


# ---------------------------------------------------------------------------
# Agent 4 — constraint extraction
# ---------------------------------------------------------------------------

@router.get("/agent4")
async def test_agent4():
    """
    Test Agent 4 (constraint extraction) on mavenerp.txt DDL + SOP.
    Returns full Agent 4 output with universal KB record wrapper: id, type, sourceagent, version, structureddata, embeddingtext, metadata, createdat, error, inputhash, status, confidence, fallbackused.
    """
    import json
    from knowledge_base.agents.agent1_tables import agent1_tables
    from knowledge_base.agents.agent2_columns import agent2_columns
    from knowledge_base.agents.agent4_constraints import agent4_constraints

    try:
        ddl_path = _KB_BASE / "knowledge_base" / "inputs" / "ddl" / "mavenerp.txt"
        sop_path = _KB_BASE / "knowledge_base" / "inputs" / "sop" / "sales-production-lifecycle.txt"

        if not ddl_path.exists():
            return {"error": f"DDL file not found at {ddl_path}"}

        with open(ddl_path, "r") as f:
            ddl_content = f.read()

        sop_content = ""
        if sop_path.exists():
            with open(sop_path, "r") as f:
                sop_content = f.read()

        state = {"ddl": ddl_content, "sop": sop_content}
        state = await agent1_tables(state)

        if state.get("error") and not state.get("tables"):
            return {"error": f"Agent 1 failed: {state.get('error')}"}

        state = await agent2_columns(state)

        if state.get("error") and not state.get("columns"):
            return {"error": f"Agent 2 failed: {state.get('error')}"}

        state = agent4_constraints(state)

        constraints = state.get("constraints", [])
        error = state.get("error")

        response = {
            "status": "success" if not error else "partial",
            "error": error,
            "summary": {
                "total_records": len(constraints),
                "bound_constraints": len([c for c in constraints if c["structureddata"]["bound"]]),
                "unbound_constraints": len([c for c in constraints if not c["structureddata"]["bound"]]),
                "records_with_embedding_text": len([c for c in constraints if c.get("embeddingtext")]),
                "records_with_metadata": len([c for c in constraints if c.get("metadata")]),
            },
            "constraints": constraints,
        }

        return response

    except Exception as e:
        logger.exception("Agent 4 test failed")
        return {
            "status": "error",
            "error": str(e),
            "traceback": str(e.__traceback__),
        }


# ---------------------------------------------------------------------------
# Agent 5 — metric extraction
# ---------------------------------------------------------------------------

@router.get("/agent5")
async def test_agent5():
    """
    Test Agent 5 (metric extraction) on mavenerp.txt DDL + SOP.
    Returns full Agent 5 output with universal KB record wrapper: id, type, sourceagent, version, structureddata, embeddingtext, metadata, createdat, error, inputhash, status, confidence, fallbackused.
    """
    import json
    from knowledge_base.agents.agent1_tables import agent1_tables
    from knowledge_base.agents.agent2_columns import agent2_columns
    from knowledge_base.agents.agent5_metrics import agent5_metrics

    try:
        ddl_path = _KB_BASE / "knowledge_base" / "inputs" / "ddl" / "mavenerp.txt"
        sop_path = _KB_BASE / "knowledge_base" / "inputs" / "sop" / "sales-production-lifecycle.txt"

        if not ddl_path.exists():
            return {"error": f"DDL file not found at {ddl_path}"}

        with open(ddl_path, "r") as f:
            ddl_content = f.read()

        sop_content = ""
        if sop_path.exists():
            with open(sop_path, "r") as f:
                sop_content = f.read()

        state = {"ddl": ddl_content, "sop": sop_content}
        state = await agent1_tables(state)

        if state.get("error") and not state.get("tables"):
            return {"error": f"Agent 1 failed: {state.get('error')}"}

        state = await agent2_columns(state)

        if state.get("error") and not state.get("columns"):
            return {"error": f"Agent 2 failed: {state.get('error')}"}

        state = agent5_metrics(state)

        metrics = state.get("metrics", [])
        error = state.get("error")

        response = {
            "status": "success" if not error else "partial",
            "error": error,
            "summary": {
                "total_records": len(metrics),
                "bound_metrics": len([m for m in metrics if m["structureddata"]["bound"]]),
                "unbound_metrics": len([m for m in metrics if not m["structureddata"]["bound"]]),
                "conflict_metrics": len([m for m in metrics if m["structureddata"]["conflict_flag"]]),
                "records_with_embedding_text": len([m for m in metrics if m.get("embeddingtext")]),
                "records_with_metadata": len([m for m in metrics if m.get("metadata")]),
            },
            "metrics": metrics,
        }

        return response

    except Exception as e:
        logger.exception("Agent 5 test failed")
        return {
            "status": "error",
            "error": str(e),
            "traceback": str(e.__traceback__),
        }


# ---------------------------------------------------------------------------
# Agent 6 — derived logic extraction
# ---------------------------------------------------------------------------

@router.get("/agent6")
async def test_agent6():
    """
    Test Agent 6 (derived logic extraction) on mavenerp.txt DDL + SOP.
    Returns full Agent 6 output with universal KB record wrapper: id, type, sourceagent, version, structureddata, embeddingtext, metadata, createdat, error, inputhash, status, confidence, fallbackused.
    """
    import json
    from knowledge_base.agents.agent1_tables import agent1_tables
    from knowledge_base.agents.agent2_columns import agent2_columns
    from knowledge_base.agents.agent6_derived_logic import agent6_derived_logic

    try:
        ddl_path = _KB_BASE / "knowledge_base" / "inputs" / "ddl" / "mavenerp.txt"
        sop_path = _KB_BASE / "knowledge_base" / "inputs" / "sop" / "sales-production-lifecycle.txt"

        if not ddl_path.exists():
            return {"error": f"DDL file not found at {ddl_path}"}

        with open(ddl_path, "r") as f:
            ddl_content = f.read()

        sop_content = ""
        if sop_path.exists():
            with open(sop_path, "r") as f:
                sop_content = f.read()

        state = {"ddl": ddl_content, "sop": sop_content}
        state = await agent1_tables(state)

        if state.get("error") and not state.get("tables"):
            return {"error": f"Agent 1 failed: {state.get('error')}"}

        state = await agent2_columns(state)

        if state.get("error") and not state.get("columns"):
            return {"error": f"Agent 2 failed: {state.get('error')}"}

        state = agent6_derived_logic(state)

        derivedlogic = state.get("derivedlogic", [])
        error = state.get("error")

        response = {
            "status": "success" if not error else "partial",
            "error": error,
            "summary": {
                "total_records": len(derivedlogic),
                "resolved_logic": len([d for d in derivedlogic if not d["structureddata"]["has_unresolved"]]),
                "unresolved_logic": len([d for d in derivedlogic if d["structureddata"]["has_unresolved"]]),
                "records_with_embedding_text": len([d for d in derivedlogic if d.get("embeddingtext")]),
                "records_with_metadata": len([d for d in derivedlogic if d.get("metadata")]),
            },
            "derivedlogic": derivedlogic,
        }

        return response

    except Exception as e:
        logger.exception("Agent 6 test failed")
        return {
            "status": "error",
            "error": str(e),
            "traceback": str(e.__traceback__),
        }


# ---------------------------------------------------------------------------
# Agent 7 — business rule extraction
# ---------------------------------------------------------------------------

@router.get("/agent7")
async def test_agent7():
    """
    Test Agent 7 (business rule extraction) on mavenerp.txt DDL + SOP.
    Returns full Agent 7 output with universal KB record wrapper: id, type, sourceagent, version, structureddata, embeddingtext, metadata, createdat, error, inputhash, status, confidence, fallbackused.
    """
    import json
    from knowledge_base.agents.agent1_tables import agent1_tables
    from knowledge_base.agents.agent2_columns import agent2_columns
    from knowledge_base.agents.agent7_business_rules import agent7_business_rules

    try:
        ddl_path = _KB_BASE / "knowledge_base" / "inputs" / "ddl" / "mavenerp.txt"
        sop_path = _KB_BASE / "knowledge_base" / "inputs" / "sop" / "sales-production-lifecycle.txt"

        if not ddl_path.exists():
            return {"error": f"DDL file not found at {ddl_path}"}

        with open(ddl_path, "r") as f:
            ddl_content = f.read()

        sop_content = ""
        if sop_path.exists():
            with open(sop_path, "r") as f:
                sop_content = f.read()

        state = {"ddl": ddl_content, "sop": sop_content}
        state = await agent1_tables(state)

        if state.get("error") and not state.get("tables"):
            return {"error": f"Agent 1 failed: {state.get('error')}"}

        state = await agent2_columns(state)

        if state.get("error") and not state.get("columns"):
            return {"error": f"Agent 2 failed: {state.get('error')}"}

        state = agent7_business_rules(state)

        businessrules = state.get("businessrules", [])
        error = state.get("error")

        response = {
            "status": "success" if not error else "partial",
            "error": error,
            "summary": {
                "total_records": len(businessrules),
                "with_schema_binding": len([r for r in businessrules if r["structureddata"]["has_schema_binding"]]),
                "without_schema_binding": len([r for r in businessrules if not r["structureddata"]["has_schema_binding"]]),
                "records_with_embedding_text": len([r for r in businessrules if r.get("embeddingtext")]),
                "records_with_metadata": len([r for r in businessrules if r.get("metadata")]),
                "rule_type_breakdown": {
                    "access_control": len([r for r in businessrules if r["structureddata"]["rule_type"] == "access_control"]),
                    "data_quality": len([r for r in businessrules if r["structureddata"]["rule_type"] == "data_quality"]),
                    "process_policy": len([r for r in businessrules if r["structureddata"]["rule_type"] == "process_policy"]),
                    "calculation": len([r for r in businessrules if r["structureddata"]["rule_type"] == "calculation"]),
                    "classification": len([r for r in businessrules if r["structureddata"]["rule_type"] == "classification"]),
                    "restriction": len([r for r in businessrules if r["structureddata"]["rule_type"] == "restriction"]),
                    "default_behavior": len([r for r in businessrules if r["structureddata"]["rule_type"] == "default_behavior"]),
                    "other": len([r for r in businessrules if r["structureddata"]["rule_type"] == "other"]),
                },
            },
            "businessrules": businessrules,
        }

        return response

    except Exception as e:
        logger.exception("Agent 7 test failed")
        return {
            "status": "error",
            "error": str(e),
            "traceback": str(e.__traceback__),
        }


# ---------------------------------------------------------------------------
# Agent 8 — role mapping
# ---------------------------------------------------------------------------

@router.get("/agent8")
async def test_agent8():
    """
    Test Agent 8 (role mapping) on mavenerp.txt DDL + SOP.
    Returns full Agent 8 output with universal KB record wrapper: id, type, sourceagent, version, structureddata, embeddingtext, metadata, createdat, error, inputhash, status, confidence, fallbackused.
    """
    import json
    from knowledge_base.agents.agent1_tables import agent1_tables
    from knowledge_base.agents.agent2_columns import agent2_columns
    from knowledge_base.agents.agent8_role_mapping import agent8_role_mapping

    try:
        ddl_path = _KB_BASE / "knowledge_base" / "inputs" / "ddl" / "mavenerp.txt"
        sop_path = _KB_BASE / "knowledge_base" / "inputs" / "sop" / "sales-production-lifecycle.txt"

        if not ddl_path.exists():
            return {"error": f"DDL file not found at {ddl_path}"}

        with open(ddl_path, "r") as f:
            ddl_content = f.read()

        sop_content = ""
        if sop_path.exists():
            with open(sop_path, "r") as f:
                sop_content = f.read()

        state = {"ddl": ddl_content, "sop": sop_content}
        state = await agent1_tables(state)

        if state.get("error") and not state.get("tables"):
            return {"error": f"Agent 1 failed: {state.get('error')}"}

        state = await agent2_columns(state)

        if state.get("error") and not state.get("columns"):
            return {"error": f"Agent 2 failed: {state.get('error')}"}

        state = agent8_role_mapping(state)

        rolemappings = state.get("rolemappings", [])
        error = state.get("error")

        response = {
            "status": "success" if not error else "partial",
            "error": error,
            "summary": {
                "total_records": len(rolemappings),
                "exact_matches": len([r for r in rolemappings if r["structureddata"]["match_type"] == "exact"]),
                "partial_matches": len([r for r in rolemappings if r["structureddata"]["match_type"] == "partial"]),
                "semantic_matches": len([r for r in rolemappings if r["structureddata"]["match_type"] == "semantic"]),
                "bound_mappings": len([r for r in rolemappings if r["structureddata"]["bound"]]),
                "unbound_mappings": len([r for r in rolemappings if not r["structureddata"]["bound"]]),
                "records_with_embedding_text": len([r for r in rolemappings if r.get("embeddingtext")]),
                "records_with_metadata": len([r for r in rolemappings if r.get("metadata")]),
            },
            "rolemappings": rolemappings,
        }

        return response

    except Exception as e:
        logger.exception("Agent 8 test failed")
        return {
            "status": "error",
            "error": str(e),
            "traceback": str(e.__traceback__),
        }


# ---------------------------------------------------------------------------
# Agent 9 — flow extraction
# ---------------------------------------------------------------------------

@router.get("/agent9")
async def test_agent9():
    """
    Test Agent 9 (flow extraction) on mavenerp.txt DDL + SOP.
    Returns full Agent 9 output with universal KB record wrapper: id, type, sourceagent, version, structureddata, embeddingtext, metadata, createdat, error, inputhash, status, confidence, fallbackused.
    """
    import json
    from knowledge_base.agents.agent1_tables import agent1_tables
    from knowledge_base.agents.agent2_columns import agent2_columns
    from knowledge_base.agents.agent9_flows import agent9_flows

    try:
        ddl_path = _KB_BASE / "knowledge_base" / "inputs" / "ddl" / "mavenerp.txt"
        sop_path = _KB_BASE / "knowledge_base" / "inputs" / "sop" / "sales-production-lifecycle.txt"

        if not ddl_path.exists():
            return {"error": f"DDL file not found at {ddl_path}"}

        with open(ddl_path, "r") as f:
            ddl_content = f.read()

        sop_content = ""
        if sop_path.exists():
            with open(sop_path, "r") as f:
                sop_content = f.read()

        state = {"ddl": ddl_content, "sop": sop_content}
        state = await agent1_tables(state)

        if state.get("error") and not state.get("tables"):
            return {"error": f"Agent 1 failed: {state.get('error')}"}

        state = await agent2_columns(state)

        if state.get("error") and not state.get("columns"):
            return {"error": f"Agent 2 failed: {state.get('error')}"}

        state["capabilitymap"] = {"trigger_decisions": {"run_agent9_flows": True}}

        state = agent9_flows(state)

        flows = state.get("flows", [])
        error = state.get("error")

        response = {
            "status": "success" if not error else "partial",
            "error": error,
            "summary": {
                "total_records": len(flows),
                "with_schema_binding": len([f for f in flows if f["structureddata"]["has_schema_binding"]]),
                "without_schema_binding": len([f for f in flows if not f["structureddata"]["has_schema_binding"]]),
                "records_with_embedding_text": len([f for f in flows if f.get("embeddingtext")]),
                "records_with_metadata": len([f for f in flows if f.get("metadata")]),
            },
            "flows": flows,
        }

        return response

    except Exception as e:
        logger.exception("Agent 9 test failed")
        return {
            "status": "error",
            "error": str(e),
            "traceback": str(e.__traceback__),
        }


# ---------------------------------------------------------------------------
# Agent 10 — KPI builder
# ---------------------------------------------------------------------------

@router.get("/agent10")
async def test_agent10():
    """
    Test Agent 10 (KPI builder) on mavenerp.txt DDL + SOP.
    Returns full Agent 10 output with universal KB record wrapper: id, type, sourceagent, version, structureddata, embeddingtext, metadata, createdat, error, inputhash, status, confidence, fallbackused.
    """
    import json
    from knowledge_base.agents.agent1_tables import agent1_tables
    from knowledge_base.agents.agent2_columns import agent2_columns
    from knowledge_base.agents.agent5_metrics import agent5_metrics
    from knowledge_base.agents.agent6_derived_logic import agent6_derived_logic
    from knowledge_base.agents.agent10_kpis import agent10_kpis

    try:
        ddl_path = _KB_BASE / "knowledge_base" / "inputs" / "ddl" / "mavenerp.txt"
        sop_path = _KB_BASE / "knowledge_base" / "inputs" / "sop" / "sales-production-lifecycle.txt"

        if not ddl_path.exists():
            return {"error": f"DDL file not found at {ddl_path}"}

        with open(ddl_path, "r") as f:
            ddl_content = f.read()

        sop_content = ""
        if sop_path.exists():
            with open(sop_path, "r") as f:
                sop_content = f.read()

        state = {"ddl": ddl_content, "sop": sop_content}
        state = await agent1_tables(state)

        if state.get("error") and not state.get("tables"):
            return {"error": f"Agent 1 failed: {state.get('error')}"}

        state = await agent2_columns(state)

        if state.get("error") and not state.get("columns"):
            return {"error": f"Agent 2 failed: {state.get('error')}"}

        state["capabilitymap"] = {
            "trigger_decisions": {
                "run_agent5_metrics": True,
                "run_agent6_derived_logic": True,
                "run_agent10_kpis": True,
            }
        }

        state = agent5_metrics(state)

        if state.get("error") and not state.get("metrics"):
            return {"error": f"Agent 5 failed: {state.get('error')}"}

        state = agent6_derived_logic(state)

        if state.get("error") and not state.get("derivedlogic"):
            return {"error": f"Agent 6 failed: {state.get('error')}"}

        state = agent10_kpis(state)

        kpis = state.get("kpis", [])
        metrics = state.get("metrics", [])
        derivedlogic = state.get("derivedlogic", [])
        error = state.get("error")

        response = {
            "status": "success" if not error else "partial",
            "error": error,
            "input": {
                "metrics_count": len(metrics),
                "derivedlogic_count": len(derivedlogic),
                "metrics": metrics,
                "derivedlogic": derivedlogic,
            },
            "output": {
                "summary": {
                    "total_records": len(kpis),
                    "with_unresolved_deps": len([k for k in kpis if k["structureddata"]["has_unresolved"]]),
                    "without_unresolved_deps": len([k for k in kpis if not k["structureddata"]["has_unresolved"]]),
                    "records_with_embedding_text": len([k for k in kpis if k.get("embeddingtext")]),
                    "records_with_metadata": len([k for k in kpis if k.get("metadata")]),
                },
                "kpis": kpis,
            },
        }

        return response

    except Exception as e:
        logger.exception("Agent 10 test failed")
        return {
            "status": "error",
            "error": str(e),
            "traceback": str(e.__traceback__),
        }




# ---------------------------------------------------------------------------
# Agent 12 — Validation Authority (full pipeline 0-12)
# ---------------------------------------------------------------------------

@router.get("/agent12")
async def test_agent12(
    company_code: str = Query(default="TEST", description="Company code to scope the artifact (e.g. MAVEN)"),
):
    """
    Test Agent 12 (Validation Authority) on full pipeline (Agents 0-12).
    Respects Agent 0 trigger decisions strictly.
    Waits for all triggered agents to complete before moving to Agent 12.
    Retries until at least one record is produced.
    """
    import json
    import time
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

    max_retries = 3
    attempt = 0

    while attempt < max_retries:
        attempt += 1
        try:
            ddl_path = _KB_BASE / "knowledge_base" / "inputs" / "ddl" / "mavenerp.txt"
            sop_path = _KB_BASE / "knowledge_base" / "inputs" / "sop" / "sales-production-lifecycle.txt"

            if not ddl_path.exists():
                return {"error": f"DDL file not found at {ddl_path}"}

            with open(ddl_path, "r") as f:
                ddl_content = f.read()

            sop_content = ""
            if sop_path.exists():
                with open(sop_path, "r") as f:
                    sop_content = f.read()

            state = {"ddl": ddl_content, "sop": sop_content}

            agent_timings = {}

            start_time = time.time()
            state = await agent0_capability_detector(state)
            agent_timings["agent0"] = time.time() - start_time
            logger.info(f"Agent 0 completed in {agent_timings['agent0']:.2f}s")

            agent0_result = state.get("capabilitymap", {})
            trigger_decisions = agent0_result.get("trigger_decisions", {})

            if state.get("halt"):
                return {
                    "status": "halted",
                    "error": state.get("error"),
                    "agent0_result": agent0_result,
                    "attempt": attempt,
                }

            start_time = time.time()
            state = await agent1_tables(state)
            agent_timings["agent1"] = time.time() - start_time
            logger.info(f"Agent 1 completed in {agent_timings['agent1']:.2f}s")

            if state.get("error") and not state.get("tables"):
                logger.warning(f"Agent 1 failed on attempt {attempt}: {state.get('error')}")
                if attempt < max_retries:
                    continue
                return {"status": "error", "error": f"Agent 1 failed: {state.get('error')}", "attempt": attempt}

            start_time = time.time()
            state = await agent2_columns(state)
            agent_timings["agent2"] = time.time() - start_time
            logger.info(f"Agent 2 completed in {agent_timings['agent2']:.2f}s")

            if state.get("error") and not state.get("columns"):
                logger.warning(f"Agent 2 failed on attempt {attempt}: {state.get('error')}")
                if attempt < max_retries:
                    continue
                return {"status": "error", "error": f"Agent 2 failed: {state.get('error')}", "attempt": attempt}

            start_time = time.time()
            state = await agent3_relationships(state)
            agent_timings["agent3"] = time.time() - start_time
            logger.info(f"Agent 3 completed in {agent_timings['agent3']:.2f}s")

            triggered_agents_executed = []

            if trigger_decisions.get("run_agent4_constraints"):
                start_time = time.time()
                state = agent4_constraints(state)
                agent_timings["agent4"] = time.time() - start_time
                logger.info(f"Agent 4 completed in {agent_timings['agent4']:.2f}s")
                triggered_agents_executed.append("agent4")

            if trigger_decisions.get("run_agent5_metrics"):
                start_time = time.time()
                state = agent5_metrics(state)
                agent_timings["agent5"] = time.time() - start_time
                logger.info(f"Agent 5 completed in {agent_timings['agent5']:.2f}s")
                triggered_agents_executed.append("agent5")

            if trigger_decisions.get("run_agent6_derived_logic"):
                start_time = time.time()
                state = agent6_derived_logic(state)
                agent_timings["agent6"] = time.time() - start_time
                logger.info(f"Agent 6 completed in {agent_timings['agent6']:.2f}s")
                triggered_agents_executed.append("agent6")

            if trigger_decisions.get("run_agent7_business_rules"):
                start_time = time.time()
                state = agent7_business_rules(state)
                agent_timings["agent7"] = time.time() - start_time
                logger.info(f"Agent 7 completed in {agent_timings['agent7']:.2f}s")
                triggered_agents_executed.append("agent7")

            if trigger_decisions.get("run_agent8_role_mapping"):
                start_time = time.time()
                state = agent8_role_mapping(state)
                agent_timings["agent8"] = time.time() - start_time
                logger.info(f"Agent 8 completed in {agent_timings['agent8']:.2f}s")
                triggered_agents_executed.append("agent8")

            if trigger_decisions.get("run_agent9_flows"):
                start_time = time.time()
                state = agent9_flows(state)
                agent_timings["agent9"] = time.time() - start_time
                logger.info(f"Agent 9 completed in {agent_timings['agent9']:.2f}s")
                triggered_agents_executed.append("agent9")

            for agent_name in triggered_agents_executed:
                if state.get("error"):
                    logger.warning(f"{agent_name} may have failed on attempt {attempt}")

            logger.info(f"Agent 10: Running (mandatory)...")
            start_time = time.time()
            state = agent10_kpis(state)
            agent_timings["agent10"] = time.time() - start_time
            logger.info(f"Agent 10 completed in {agent_timings['agent10']:.2f}s")
            logger.info(f"Agent 10: Produced {len(state.get('kpis', []))} KPIs")

            start_time = time.time()
            state = agent12_validation(state)
            agent_timings["agent12"] = time.time() - start_time
            logger.info(f"Agent 12 completed in {agent_timings['agent12']:.2f}s")

            from knowledge_base.graph.build_graph import build_final_graph
            state = build_final_graph(state)

            knowledgebase = state.get("knowledgebase", [])
            issueslog = state.get("issueslog", [])

            total_records = len(knowledgebase) + len(issueslog)
            if total_records == 0 and attempt < max_retries:
                logger.warning(f"Attempt {attempt}: No records produced, retrying...")
                continue

            results_dir = _KB_BASE / "knowledge_base" / "results"
            results_dir.mkdir(parents=True, exist_ok=True)
            logger.info(f"Results folder: {results_dir}")

            def write_agent_result(agent_name, agent_data, record_count):
                result_file = results_dir / f"{agent_name}_results.md"
                content = f"""# {agent_name.upper()} Results

**Execution Time:** {datetime.now().isoformat()}
**Records Produced:** {record_count}

## Summary
- Agent: {agent_name}
- Status: Complete
- Record Count: {record_count}

## All Records
```json
{json.dumps(agent_data, indent=2)}
```

## Statistics
- Total records: {record_count}
"""
                with open(result_file, "w") as f:
                    f.write(content)
                return str(result_file)

            agent0_result_file = results_dir / "agent0_trigger_results.md"
            agent0_content = f"""# AGENT 0 - Capability Detector Results

**Execution Time:** {datetime.now().isoformat()}

## Trigger Decisions
```json
{json.dumps(trigger_decisions, indent=2)}
```

## Overall Capability Map
```json
{json.dumps(agent0_result, indent=2)}
```

## Summary
- Overall Confidence: {agent0_result.get('overall_confidence', 'N/A')}
- Has SOP: {agent0_result.get('has_sop', False)}
- Triggered Agents: {len([a for a in trigger_decisions.values() if a])}
"""
            with open(agent0_result_file, "w") as f:
                f.write(agent0_content)

            result_files = {
                "agent0": str(agent0_result_file),
                "agent1": write_agent_result("agent1_tables", state.get("table_annotations", []), len(state.get("table_annotations", []))),
                "agent2": write_agent_result("agent2_columns", state.get("column_annotations", []), len(state.get("column_annotations", []))),
                "agent3": write_agent_result("agent3_relationships", state.get("relationship_annotations", []), len(state.get("relationship_annotations", []))),
                "agent4": write_agent_result("agent4_constraints", state.get("constraints", []), len(state.get("constraints", []))),
                "agent5": write_agent_result("agent5_metrics", state.get("metrics", []), len(state.get("metrics", []))),
                "agent6": write_agent_result("agent6_derived_logic", state.get("derivedlogic", []), len(state.get("derivedlogic", []))),
                "agent7": write_agent_result("agent7_business_rules", state.get("businessrules", []), len(state.get("businessrules", []))),
                "agent8": write_agent_result("agent8_role_mapping", state.get("rolemappings", []), len(state.get("rolemappings", []))),
                "agent9": write_agent_result("agent9_flows", state.get("flows", []), len(state.get("flows", []))),
                "agent10": write_agent_result("agent10_kpis", state.get("kpis", []), len(state.get("kpis", []))),
            }

            agent12_result_file = results_dir / "agent12_validation_results.md"
            agent12_content = f"""# AGENT 12 - Validation Authority Results

**Execution Time:** {datetime.now().isoformat()}

## Validation Summary
- Accepted Records: {len(knowledgebase)}
- Rejected Records: {len(issueslog)}
- Total Records: {len(knowledgebase) + len(issueslog)}
- LLM Validation: {state.get('llm_validation_summary', 'Not performed')}

## Accepted Records (first 5)
```json
{json.dumps(knowledgebase[:5], indent=2)}
```

## Rejected Records (first 5)
```json
{json.dumps(issueslog[:5], indent=2)}
```

## Validation Details
```json
{json.dumps(state.get('validation_summary', {}), indent=2)}
```
"""
            with open(agent12_result_file, "w") as f:
                f.write(agent12_content)

            result_files["agent12"] = str(agent12_result_file)

            from knowledge_base.storage.artifact_store import upsert_kb_artifact
            try:
                async with db_manager.SessionLocal() as _db:
                    await upsert_kb_artifact(_db, company_code, 0, state)
                logger.info(f"Saved KB artifact to DB: {len(knowledgebase)} accepted, {len(issueslog)} rejected")
                result_files["kb_artifact"] = f"db:kb_pipeline_artifacts company={company_code}"
            except Exception as _ae:
                logger.warning("[test/agent12] artifact upsert failed (non-fatal): %s", _ae)

            result_files["graph_summary"] = "stored in db:kb_pipeline_artifacts"

            graph_data = state.get("graph", {})
            graph_stats = graph_data.get("statistics", {})

            per_agent_records = {
                "agent1_tables": {
                    "count": len(state.get("table_annotations", [])),
                    "records": state.get("table_annotations", []),
                },
                "agent2_columns": {
                    "count": len(state.get("column_annotations", [])),
                    "records": state.get("column_annotations", []),
                },
                "agent3_relationships": {
                    "count": len(state.get("relationship_annotations", [])),
                    "records": state.get("relationship_annotations", []),
                },
                "agent4_constraints": {
                    "count": len(state.get("constraints", [])),
                    "records": state.get("constraints", []),
                },
                "agent5_metrics": {
                    "count": len(state.get("metrics", [])),
                    "records": state.get("metrics", []),
                },
                "agent6_derived_logic": {
                    "count": len(state.get("derivedlogic", [])),
                    "records": state.get("derivedlogic", []),
                },
                "agent7_business_rules": {
                    "count": len(state.get("businessrules", [])),
                    "records": state.get("businessrules", []),
                },
                "agent8_role_mapping": {
                    "count": len(state.get("rolemappings", [])),
                    "records": state.get("rolemappings", []),
                },
                "agent9_flows": {
                    "count": len(state.get("flows", [])),
                    "records": state.get("flows", []),
                },
                "agent10_kpis": {
                    "count": len(state.get("kpis", [])),
                    "records": state.get("kpis", []),
                },
            }

            response = {
                "status": "success",
                "message": "Agent 12 validation complete with results saved",
                "attempt": attempt,
                "results_folder": str(results_dir),
                "result_files": result_files,
                "agent_timings": agent_timings,
                "total_pipeline_time": sum(agent_timings.values()),
                "overall_info": {
                    "agent0_confidence": agent0_result.get("overall_confidence"),
                    "has_sop": agent0_result.get("has_sop"),
                    "triggered_agents": triggered_agents_executed,
                    "total_records_produced": sum(r["count"] for r in per_agent_records.values()),
                    "accepted_records": len(knowledgebase),
                    "rejected_records": len(issueslog),
                    "llm_validation_summary": state.get("llm_validation_summary", "Not performed"),
                },
                "graph_build": state.get("graph_build_summary", {"status": "not_run"}),
                "graph_storage": {
                    "tables_count": graph_stats.get("tables", {}).get("total", 0),
                    "joins_count": graph_stats.get("joins", {}).get("total", 0),
                    "components_count": graph_stats.get("connectivity", {}).get("connected_components", 0),
                },
                "per_agent_records": per_agent_records,
            }

            return response

        except Exception as e:
            logger.exception(f"Agent 12 test failed on attempt {attempt}")
            if attempt < max_retries:
                logger.info(f"Retrying... (attempt {attempt + 1}/{max_retries})")
                continue
            return {
                "status": "error",
                "error": str(e),
                "attempt": attempt,
            }

    return {
        "status": "error",
        "error": "Failed to produce at least one record after maximum retries",
        "max_retries": max_retries,
    }


# ---------------------------------------------------------------------------
# Graph Builder — full graph construction test
# ---------------------------------------------------------------------------

@router.get("/graph")
async def test_graph():
    """
    Test Graph Builder — runs Agent 0 → 1 → 2 → 3 and builds a complete graph.

    Returns:
      - Graph statistics (tables, joins, components, connectivity)
      - Sample tables with metadata
      - Sample joins with conditions
      - Connected components breakdown
      - Column index sample
      - Join index diagnostics
    """
    import json
    from knowledge_base.agents.agent0_capability import agent0_capability_detector
    from knowledge_base.agents.agent1_tables import agent1_tables
    from knowledge_base.agents.agent2_columns import agent2_columns
    from knowledge_base.agents.agent3_relationships import agent3_relationships
    from knowledge_base.graph.build_graph import (
        _agent1_dict_from_state,
        _agent3_dict_from_records,
        parse_tables,
        parse_joins,
        crosswire,
        connected_components,
        build_column_index,
        build_join_index,
        compute_stats,
        _assemble_kb,
    )

    try:
        ddl_path = _KB_BASE / "knowledge_base" / "inputs" / "ddl" / "mavenerp.txt"
        if not ddl_path.exists():
            return {"error": f"DDL file not found at {ddl_path}"}

        with open(ddl_path, "r") as f:
            ddl_content = f.read()

        logger.info("Graph Builder Test: Starting Agent 0 → 1 → 2 → 3 pipeline")

        state = {"ddl": ddl_content, "sop": ""}
        state = await agent0_capability_detector(state)

        if state.get("halt"):
            return {
                "status": "halted",
                "error": state.get("error"),
                "agent0_result": state.get("capabilitymap", {}),
            }

        logger.info("Graph Builder Test: Agent 0 complete")

        state = await agent1_tables(state)
        if state.get("error") and not state.get("tables"):
            return {"status": "error", "error": f"Agent 1 failed: {state.get('error')}"}

        logger.info(f"Graph Builder Test: Agent 1 complete — {len(state.get('tables', []))} tables parsed")

        state = await agent2_columns(state)
        if state.get("error") and not state.get("columns"):
            return {"status": "error", "error": f"Agent 2 failed: {state.get('error')}"}

        logger.info(f"Graph Builder Test: Agent 2 complete — {len(state.get('columns', []))} columns profiled")

        state = await agent3_relationships(state)

        logger.info(f"Graph Builder Test: Agent 3 complete — {len(state.get('relationships_all', []))} relationships discovered")

        logger.info("Graph Builder Test: Building graph from Agent 1 + Agent 3 output")

        agent1_data = _agent1_dict_from_state(state)
        agent3_data = _agent3_dict_from_records(state.get("relationship_annotations", []))

        tables = parse_tables(agent1_data)
        joins, pair_index = parse_joins(agent3_data, tables)
        crosswire(tables, joins)
        components = connected_components(tables, joins)
        column_index = build_column_index(tables)
        join_index = build_join_index(joins)
        stats = compute_stats(tables, joins, components)

        kb = _assemble_kb(tables, joins, components, column_index, join_index,
                          stats, "test_graph_builder")

        logger.info(f"Graph Builder Test: Graph complete — {len(tables)} tables, {len(joins)} joins, {len(components)} components")

        output_dir = _KB_BASE / "kb_artifacts"
        output_dir.mkdir(parents=True, exist_ok=True)
        kb_path = output_dir / "kb.json"

        try:
            with open(kb_path, "w", encoding="utf-8") as f:
                json.dump(kb, f, indent=2, ensure_ascii=False)
            logger.info(f"Graph Builder Test: KB saved to {kb_path}")
            kb_saved = True
            kb_save_path = str(kb_path)
        except Exception as e:
            logger.warning(f"Graph Builder Test: Could not save KB: {e}")
            kb_saved = False
            kb_save_path = None

        response = {
            "status": "success",
            "kb_saved": kb_saved,
            "kb_path": kb_save_path,
            "statistics": stats,
            "sample_tables": [
                {
                    "name": tname,
                    "type": tdata.get("table_type"),
                    "columns": len(tdata.get("columns", [])),
                    "primary_key": tdata.get("primary_key", []),
                    "join_count": tdata.get("join_count", 0),
                    "neighbours": tdata.get("neighbour_tables", [])[:5],
                    "embedding_text": tdata.get("embedding_text", "")[:100] + "...",
                }
                for tname, tdata in list(tables.items())[:10]
            ],
            "sample_joins": [
                {
                    "join_id": j.get("join_id"),
                    "left_table": j.get("left_table"),
                    "left_column": j.get("left_column"),
                    "right_table": j.get("right_table"),
                    "right_column": j.get("right_column"),
                    "join_sql": j.get("join_sql"),
                    "edge_type": j.get("edge_type"),
                    "confidence": j.get("confidence"),
                    "weight": j.get("weight"),
                    "is_best_for_pair": j.get("is_best_for_pair"),
                }
                for j in joins[:15]
            ],
            "components_breakdown": [
                {
                    "component_id": c.get("component_id"),
                    "size": c.get("size"),
                    "tables": c.get("tables", [])[:10],
                }
                for c in components[:5]
            ],
            "column_index_sample": {
                col: tables_list[:5]
                for col, tables_list in list(column_index.items())[:10]
            },
            "join_index_diagnostics": {
                "tables_indexed": len(join_index.get("by_table", {})),
                "columns_indexed": len(join_index.get("by_column", {})),
                "pairs_indexed": len(join_index.get("by_pair", {})),
                "best_joins_available": len(join_index.get("best_by_pair", {})),
            },
            "kb_structure": {
                "has_meta": "_meta" in kb,
                "has_llm_instructions": "llm_instructions" in kb,
                "has_statistics": "statistics" in kb,
                "has_tables": "tables" in kb,
                "has_joins": "joins" in kb,
                "has_indexes": "indexes" in kb,
                "has_column_index": "column_index" in kb,
                "has_components": "components" in kb,
            },
        }

        return response

    except Exception as e:
        logger.exception("Graph builder test failed")
        return {
            "status": "error",
            "error": str(e),
            "traceback": str(e.__traceback__),
        }
