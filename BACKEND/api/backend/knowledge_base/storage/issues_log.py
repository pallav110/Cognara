"""
Issues Log — Persists rejected and review records from Agent 12.

Writes issueslog.json containing:
  - rejected records with _rejection_reason
  - review records with _review_reason
  - validation_summary counts

Also provides a loader and query helpers so the FastAPI router can
surface issues to the user without re-running the pipeline.
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Atomic write helper (same pattern as kb_store)
# ---------------------------------------------------------------------------

def _atomic_write_json(path: str, data: Any) -> None:
    dir_name = os.path.dirname(path) or "."
    os.makedirs(dir_name, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=dir_name, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, default=str)
        os.replace(tmp_path, path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


# ---------------------------------------------------------------------------
# Save
# ---------------------------------------------------------------------------

def save_issues_log(
    state: Dict[str, Any],
    issues_path: str,
) -> str:
    """
    Persist the issues log from a completed pipeline state.

    Writes a single issueslog.json containing rejected records,
    review records, and the validation summary.

    Args:
        state:       Final PipelineState from run_pipeline().
        issues_path: Destination path for issueslog.json.

    Returns:
        The path written.

    Raises:
        IOError: on write failure.
    """
    rejected: List[Dict[str, Any]] = state.get("issueslog") or []
    review: List[Dict[str, Any]] = state.get("review_records") or []
    summary: Dict[str, Any] = state.get("validation_summary") or {}

    payload = {
        "schema_version": "1.0",
        "input_hash": state.get("input_hash"),
        "validation_summary": summary,
        "rejected_count": len(rejected),
        "review_count": len(review),
        "rejected": rejected,
        "review": review,
    }

    _atomic_write_json(issues_path, payload)
    logger.info(
        "issues_log: wrote %d rejected + %d review records to %s",
        len(rejected), len(review), issues_path,
    )
    return issues_path


# ---------------------------------------------------------------------------
# Load
# ---------------------------------------------------------------------------

def load_issues_log(issues_path: str) -> Dict[str, Any]:
    """
    Load a previously saved issueslog.json.

    Returns the full payload dict:
        {
            "schema_version": "1.0",
            "input_hash": "...",
            "validation_summary": {...},
            "rejected_count": N,
            "review_count": M,
            "rejected": [...],
            "review": [...],
        }

    Raises:
        FileNotFoundError: if issues_path does not exist.
        ValueError:        if the file is not valid JSON or missing required keys.
    """
    if not os.path.exists(issues_path):
        raise FileNotFoundError(f"Issues log not found: {issues_path}")

    with open(issues_path, "r", encoding="utf-8") as f:
        try:
            payload = json.load(f)
        except json.JSONDecodeError as e:
            raise ValueError(f"Invalid JSON in issues log {issues_path}: {e}") from e

    if "rejected" not in payload:
        raise ValueError(f"Issues log missing 'rejected' key: {issues_path}")

    return payload


# ---------------------------------------------------------------------------
# Query helpers
# ---------------------------------------------------------------------------

def get_rejected_by_agent(issues_path: str) -> Dict[str, List[Dict[str, Any]]]:
    """
    Load issues log and group rejected records by source_agent.

    Returns: {"agent3": [...], "agent5": [...], ...}
    """
    payload = load_issues_log(issues_path)
    result: Dict[str, List[Dict[str, Any]]] = {}
    for record in payload.get("rejected", []):
        agent = record.get("source_agent") or "unknown"
        result.setdefault(agent, []).append(record)
    return result


def get_review_by_type(issues_path: str) -> Dict[str, List[Dict[str, Any]]]:
    """
    Load issues log and group review records by record type.

    Returns: {"join": [...], "metric": [...], ...}
    """
    payload = load_issues_log(issues_path)
    result: Dict[str, List[Dict[str, Any]]] = {}
    for record in payload.get("review", []):
        rtype = record.get("type") or "unknown"
        result.setdefault(rtype, []).append(record)
    return result


def get_rejection_reasons_summary(issues_path: str) -> Dict[str, int]:
    """
    Return a count of each unique rejection reason across all rejected records.

    Returns: {"below_confidence_threshold: ...": 5, "missing_table_reference: ...": 2, ...}
    """
    payload = load_issues_log(issues_path)
    counts: Dict[str, int] = {}
    for record in payload.get("rejected", []):
        reason = record.get("_rejection_reason") or "unknown"
        # Normalize to the reason prefix (before the colon detail)
        prefix = reason.split(":")[0].strip()
        counts[prefix] = counts.get(prefix, 0) + 1
    return counts
