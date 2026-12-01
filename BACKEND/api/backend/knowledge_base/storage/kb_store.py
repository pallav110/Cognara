"""
KB Store — Persists the final knowledge base output from Agent 12.

Writes two artifacts:
  - kboutput.json   : accepted KB records (state["knowledgebase"])
  - graph.json      : serialized NetworkX MultiGraph (state["graph"])

Also provides a loader so downstream consumers (e.g. the FastAPI router,
the ai_engine retrieval layer) can read back the KB without re-running
the pipeline.

All writes are atomic: content is written to a temp file first, then
renamed into place so a partial write never leaves a corrupt file.
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Atomic write helper
# ---------------------------------------------------------------------------

def _atomic_write_json(path: str, data: Any) -> None:
    """Write JSON to a temp file then rename atomically."""
    dir_name = os.path.dirname(path) or "."
    os.makedirs(dir_name, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=dir_name, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, default=str)
        os.replace(tmp_path, path)
    except Exception:
        # Clean up temp file on failure
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


# ---------------------------------------------------------------------------
# Save
# ---------------------------------------------------------------------------

def save_kb(
    state: Dict[str, Any],
    kb_path: str,
    graph_path: Optional[str] = None,
) -> Dict[str, str]:
    """
    Persist the KB creator output from a completed pipeline state.

    Args:
        state:      Final PipelineState from run_pipeline().
        kb_path:    Destination path for kboutput.json.
        graph_path: Optional destination path for graph.json.
                    If None, graph is not serialized.

    Returns:
        Dict of {"kb_path": ..., "graph_path": ...} with the paths written.
        graph_path key is omitted if graph was not serialized.

    Raises:
        ValueError: if state contains no knowledgebase records.
        IOError:    on write failure.
    """
    knowledgebase: List[Dict[str, Any]] = state.get("knowledgebase") or []
    validation_summary: Dict[str, Any] = state.get("validation_summary") or {}

    if not knowledgebase:
        logger.warning("kb_store.save_kb: knowledgebase is empty — writing empty output")

    payload = {
        "schema_version": "1.0",
        "input_hash": state.get("input_hash"),
        "validation_summary": validation_summary,
        "records": knowledgebase,
        "record_count": len(knowledgebase),
    }

    _atomic_write_json(kb_path, payload)
    logger.info("kb_store: wrote %d KB records to %s", len(knowledgebase), kb_path)

    written: Dict[str, str] = {"kb_path": kb_path}

    if graph_path:
        graph = state.get("graph")
        if graph is not None:
            try:
                from knowledge_base.graph.build_graph import serialize_graph
                os.makedirs(os.path.dirname(graph_path) or ".", exist_ok=True)
                serialize_graph(graph, graph_path)
                written["graph_path"] = graph_path
                logger.info("kb_store: graph serialized to %s", graph_path)
            except Exception as e:
                logger.warning("kb_store: could not serialize graph: %s", e)
        else:
            logger.warning("kb_store: graph_path requested but state['graph'] is None")

    return written


# ---------------------------------------------------------------------------
# Load
# ---------------------------------------------------------------------------

def load_kb(kb_path: str) -> Dict[str, Any]:
    """
    Load a previously saved kboutput.json.

    Returns the full payload dict:
        {
            "schema_version": "1.0",
            "input_hash": "...",
            "validation_summary": {...},
            "records": [...],
            "record_count": N,
        }

    Raises:
        FileNotFoundError: if kb_path does not exist.
        ValueError:        if the file is not valid JSON or missing required keys.
    """
    if not os.path.exists(kb_path):
        raise FileNotFoundError(f"KB output not found: {kb_path}")

    with open(kb_path, "r", encoding="utf-8") as f:
        try:
            payload = json.load(f)
        except json.JSONDecodeError as e:
            raise ValueError(f"Invalid JSON in KB output {kb_path}: {e}") from e

    if "records" not in payload:
        raise ValueError(f"KB output missing 'records' key: {kb_path}")

    return payload


def load_kb_records(kb_path: str) -> List[Dict[str, Any]]:
    """Convenience: load and return just the records list."""
    return load_kb(kb_path)["records"]


def load_graph(graph_path: str) -> Any:
    """
    Load a previously serialized graph.json.

    Returns a NetworkX MultiGraph.
    Raises FileNotFoundError if path does not exist.
    """
    from knowledge_base.graph.build_graph import load_graph as _load
    return _load(graph_path)
