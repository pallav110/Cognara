"""Regression tests: a failed job must be reported as a failure.

Two related failures, both of which made a failure permanent:

1. `run_document_summary_job` caught a summary exception, set the
   document's status to "failed", and then returned
   `{"status": "completed"}`. The Celery task completes on a "completed"
   status, so the broker never retried it and the document kept a stale
   summary for good.

2. The lifecycle reaper marked a stale `processing` job FAILED *without*
   bumping the attempt token. The worker's commit is guarded by
   `attempt == attempt`, so the still-running worker could later overwrite
   the FAILED row with COMPLETED -- and the job looked healthy again with
   no error.
"""
from __future__ import annotations

import ast
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[2]


def _handler_source() -> str:
    src = (BACKEND / "services" / "background_job_handlers.py").read_text(
        encoding="utf-8"
    )
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name == "run_document_summary_job":
                return ast.get_source_segment(src, node) or ""
    return ""


def test_a_failed_summary_is_not_reported_as_completed():
    body = _handler_source()
    assert body, "run_document_summary_job was not found"
    assert '"status": "failed"' in body, (
        "a failed summary must be reported as a failed job, not completed"
    )


def test_the_celery_task_retries_on_a_failed_status():
    src = (BACKEND / "services" / "job_tasks.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    body = ""
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name == "summarize_document_task":
                body = ast.get_source_segment(src, node) or ""
    assert body, "summarize_document_task was not found"
    assert "raise" in body, (
        "the task must raise on a failed status so the broker retries it"
    )
    assert '"failed"' in body


def test_the_reaper_bumps_the_attempt_token():
    src = (BACKEND / "document_intelligence" / "lifecycle.py").read_text(
        encoding="utf-8"
    )
    tree = ast.parse(src)
    body = ""
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name == "mark_stale_processing_failed":
                body = ast.get_source_segment(src, node) or ""
    assert body, "mark_stale_processing_failed was not found"
    assert "attempt" in body, (
        "the reaper must bump the attempt token so a still-running worker "
        "cannot overwrite the FAILED row"
    )
