"""LangSmith tracing for Mongo simple NL chat (parity with nlsql graph runs)."""

from __future__ import annotations

from nlsql.non_data_feedback.tracing import traceable

__all__ = ["traceable", "get_langsmith_run_id"]


def get_langsmith_run_id() -> str | None:
    """Root run id for the active @traceable span, if tracing is enabled."""
    try:
        from langsmith.run_helpers import get_current_run_tree

        run_tree = get_current_run_tree()
        if run_tree is None:
            return None
        run_id = getattr(run_tree, "id", None)
        return str(run_id) if run_id else None
    except Exception:
        return None
