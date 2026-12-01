"""Shared SSE envelope builders for NL-SQL stream endpoints.

Normalizes terminal events to the production ``AgentStep`` shape while
preserving nlsql-specific payload keys (``query_result``, ``chart_title``, …).
"""
from __future__ import annotations

import json
from typing import Any

from nlsql.presentation import humanize_column
from schemas import AgentStep
from services.agent_streaming_utils import (
    emit_node_complete_event,
    emit_thinking_event,
)

# Node name (``_start`` / ``_complete`` stripped) → (title, phase, start_icon)
_NODE_META: dict[str, tuple[str, str, str]] = {
    # analysis = FE "Analyzing your request" — phase1 prose streams here only
    "phase1": ("Understanding your question", "analysis", "brain"),
    "classifier": ("Classifying intent", "investigation", "brain"),
    "mini_explainer": ("Reviewing context", "investigation", "sparkles"),
    "feedback": ("Searching tables", "investigation", "search"),
    "grounding": ("Identifying tables", "investigation", "search"),
    "planner": ("Planning the query", "investigation", "list"),
    "phase2": ("Gathering context", "investigation", "book-open"),
    "phase3": ("Gathering context", "investigation", "book-open"),
    "phase4": ("Gathering context", "investigation", "book-open"),
    "sql_modifier": ("Writing SQL", "sql_generation", "code"),
    "phase5": ("Writing SQL", "sql_generation", "code"),
    "sql_from_evidence": ("Writing SQL", "sql_generation", "code"),
    "schema_explorer": ("Exploring schema", "investigation", "search"),
    "explorer": ("Exploring schema", "investigation", "search"),
    "fallback": ("Trying alternate approach", "investigation", "refresh-cw"),
    "validator": ("Checking SQL", "sql_generation", "check"),
    "executer": ("Running query", "sql_generation", "play"),
    "group_hop_plan": ("Planning cross-source hops", "investigation", "git-branch"),
    "group_hop_exec": ("Querying across sources", "sql_generation", "play"),
    "group_hop": ("Merging cross-source results", "sql_generation", "git-merge"),
    "reflection": ("Reviewing the result", "sql_generation", "refresh-cw"),
    "synthesiser": ("Composing the answer", "synthesis", "sparkles"),
    "explainer": ("Composing the answer", "synthesis", "sparkles"),
    "meta_agent": ("Composing the answer", "synthesis", "sparkles"),
}

_DEFAULT_PIPELINE_SUMMARY: dict[str, Any] = {
    "tables_used": [],
    "syntax_valid": True,
}

# UI section order: analysis always above investigation → SQL → synthesis.
PHASE_ORDER: dict[str, int] = {
    "analysis": 0,
    "investigation": 1,
    "sql_generation": 2,
    "synthesis": 3,
}


def phase_order_for(phase: str) -> int:
    return PHASE_ORDER.get(phase or "", 9)


def _attach_phase_order(frame: str) -> str:
    event = json.loads(frame.removeprefix("data: ").strip())
    event["phase_order"] = phase_order_for(str(event.get("phase") or ""))
    return f"data: {json.dumps(event)}\n\n"


def lookup_node_meta(node: str, message: str = "") -> tuple[str, str, str]:
    return _lookup_node_meta(node, message)


def _lookup_node_meta(node: str, message: str = "") -> tuple[str, str, str]:
    # Proactive engine used to emit engine_understand; nlsql phase1 owns the same UX row.
    if node == "engine_understand":
        node = "phase1"
    # Prefer live hop status copy so FE shows "Querying MySQL…" etc.
    if node.startswith("group_hop") and (message or "").strip():
        phase = "sql_generation" if "exec" in node or node == "group_hop" else "investigation"
        icon = "git-branch" if "plan" in node else "play"
        return ((message or "").strip(), phase, icon)
    title, phase, icon = _NODE_META.get(
        node,
        (message or node or "Working", "investigation", "loader"),
    )
    return title, phase, icon


def _normalize_payload(payload: dict[str, Any], session_id: int) -> dict[str, Any]:
    normalized = dict(payload)

    rows = normalized.get("data")
    if rows is None:
        rows = normalized.get("query_result")
    if rows is None:
        rows = []
    normalized["data"] = rows
    normalized["query_result"] = rows

    title = normalized.get("title")
    if title is None:
        title = normalized.get("chart_title")
    normalized["title"] = title
    normalized["chart_title"] = title

    x_axis = normalized.get("x_axis")
    if x_axis and not normalized.get("x_axis_label"):
        normalized["x_axis_label"] = humanize_column(str(x_axis))
    y_axis = normalized.get("y_axis")
    if y_axis and not normalized.get("y_axis_label"):
        normalized["y_axis_label"] = humanize_column(str(y_axis))

    if normalized.get("available_filters") is None:
        normalized["available_filters"] = []

    normalized["session_id"] = session_id
    return normalized


def build_terminal_agent_step(
    *,
    content: str,
    response_type: str,
    payload: dict[str, Any],
    session_id: int,
    message_id: int | None = None,
    pipeline_summary: dict[str, Any] | None = None,
    is_learning: bool = False,
    langsmith_run_id: str | None = None,
    step: int = 1,
) -> dict[str, Any]:
    """Build a production-compatible terminal ``final_answer`` event dict."""
    step_payload = _normalize_payload(payload, session_id)
    summary = pipeline_summary or dict(_DEFAULT_PIPELINE_SUMMARY)

    agent_step = AgentStep(
        step=step,
        message="Complete",
        is_final=True,
        step_type="final_answer",
        phase="synthesis",
        status="done",
        response_type=response_type,
        content=content,
        payload=step_payload,
        pipeline_summary=summary,
    )
    event = json.loads(agent_step.model_dump_json())
    event["type"] = "final_answer"
    if message_id is not None:
        event["message_id"] = message_id
    event["session_id"] = session_id
    if is_learning:
        event["is_learning"] = True
    if langsmith_run_id:
        event["langsmith_run_id"] = langsmith_run_id
    return event


def build_complete_event(
    *,
    session_id: int,
    message_id: int | None = None,
    pipeline_summary: dict[str, Any] | None = None,
    langsmith_run_id: str | None = None,
) -> dict[str, Any]:
    """Build the stream terminator the production FE listens for."""
    event: dict[str, Any] = {
        "type": "complete",
        "pipeline_summary": pipeline_summary or dict(_DEFAULT_PIPELINE_SUMMARY),
        "session_id": session_id,
    }
    if message_id is not None:
        event["message_id"] = message_id
    if langsmith_run_id:
        event["langsmith_run_id"] = langsmith_run_id
    return event


def thinking_event(node: str, message: str = "") -> str:
    """Map a graph node start to a production-style ``thinking`` SSE frame.

    ``title`` is the stable step label in the UI header. Long operational copy
    belongs in ``reasoning_token`` / ``node_complete.detail``, not ``message``.
    """
    title, phase, icon = _lookup_node_meta(node, message)
    return _attach_phase_order(
        emit_thinking_event(
            node=node,
            message=title,
            title=title,
            phase=phase,
            icon=icon,
        )
    )


def _node_body_detail(node: str, payload: dict[str, Any], title: str) -> str:
    """Expandable step body copy (never used as the step header)."""
    for key in ("message", "summary", "reasoning", "display_message"):
        text = str(payload.get(key) or "").strip()
        if text and not text.startswith(("{", "[", "`")):
            return text

    if node == "feedback":
        decision = str(payload.get("decision") or "")
        if decision == "no_match":
            return "No close matches in prior examples or rules; continuing with schema search."
        if decision in ("exact_match", "filter_change"):
            return "Found a similar approved query to adapt."
        if decision == "hints_only":
            return "Applying hints from similar past queries."
    if node == "grounding":
        tables = payload.get("grounded_tables") or payload.get("ranked_grounded_tables") or []
        names = [str(t) for t in tables if str(t).strip()]
        if names:
            return f"Focused on {', '.join(names)}."
        return "Could not lock tables yet."
    if node == "planner":
        steps = payload.get("checklist_steps")
        tools = payload.get("selected_tools") or []
        if steps:
            return f"Planned {steps} execution step(s) using {len(tools)} knowledge lookup(s)."
        return "Query plan ready."
    if node == "phase3":
        coverage = str(payload.get("checklist_coverage") or "").strip()
        if coverage:
            return f"Context assembled ({coverage} checklist items covered)."
        return "Context assembled for SQL generation."
    if node == "mini_explainer":
        return str(payload.get("message") or "Ready to query your data.").strip() or title
    if node == "validator":
        if payload.get("passed"):
            return "SQL passed safety checks."
        return "SQL needs adjustment."
    if node == "executer":
        rows = payload.get("rows")
        if rows is not None:
            return f"Query returned {rows} row(s)."
    if node == "reflection":
        reason = str(payload.get("reason") or "").strip()
        if reason:
            return f"Result looks good ({reason.replace('_', ' ')})."
    return title


def node_complete_event(node: str, payload: dict[str, Any]) -> str:
    """Map a graph node complete event to production-style ``node_complete`` SSE."""
    hint = str(payload.get("message") or payload.get("summary") or "")
    title, phase, _icon = _lookup_node_meta(node, hint)
    detail = _node_body_detail(node, payload, title)

    base = emit_node_complete_event(
        node=node,
        summary=title,
        title=title,
        phase=phase,
        icon="check",
    )
    if not payload and not detail:
        return base

    event = json.loads(base.removeprefix("data: ").strip())
    if detail:
        event["detail"] = detail
        event["message"] = detail
    for key, value in payload.items():
        if key in ("message", "summary"):
            continue
        event[key] = value
    event["phase_order"] = phase_order_for(phase)
    return f"data: {json.dumps(event)}\n\n"


class ThoughtStepClubber:
    """Club consecutive nodes that share the same (phase, title) Thought Process row.

    Phase1 rationale streams only under analysis / "Understanding your question".
    Investigation steps (feedback, grounding, planner, …) use distinct titles.

    Resume-after-clarification often emits ``*_complete`` without a matching
    ``*_start`` (interrupt resumes mid-node). That orphan complete opens a club
    instead of flushing a done row, so the following same-title node joins it.
    SSE payload shape is unchanged.
    """

    def __init__(self) -> None:
        self._open_key: tuple[str, str] | None = None
        self._open_node: str | None = None
        self._pending_complete: dict[str, Any] | None = None

    @staticmethod
    def _club_key(node: str, message: str = "") -> tuple[str, str]:
        meta_msg = message if node.startswith("group_hop") else ""
        title, phase, _ = _lookup_node_meta(node, meta_msg)
        return (phase, title)

    def resolve_emit_node(self, node: str) -> str:
        """Keep reasoning/tokens on the club owner so FE does not spawn a second row."""
        if not node or self._open_key is None or self._open_node is None:
            return node
        if self._club_key(node) == self._open_key:
            return self._open_node
        return node

    def on_start(self, node: str, message: str = "") -> list[str]:
        key = self._club_key(node, message)
        title, _, _ = _lookup_node_meta(node, message)
        frames: list[str] = []

        if key == self._open_key:
            # Same club still working — no new thinking row.
            return frames

        frames.extend(self.flush())
        self._open_key = key
        self._open_node = node
        self._pending_complete = None
        frames.append(thinking_event(node, message or title))
        return frames

    def on_complete(self, node: str, payload: dict[str, Any] | None = None) -> list[str]:
        payload = dict(payload or {})
        key = self._club_key(node)
        title, _, _ = _lookup_node_meta(node)

        if self._open_key is None:
            # Orphan complete (e.g. post-clarification resume skipped start).
            # Open a club and hold — next same-key node joins instead of duplicating.
            self._open_key = key
            self._open_node = node
            self._pending_complete = payload
            return [thinking_event(node)]

        if key != self._open_key:
            # Different step completed while another club is open: close old, open new.
            frames = self.flush()
            self._open_key = key
            self._open_node = node
            self._pending_complete = payload
            frames.append(thinking_event(node))
            return frames

        # Hold complete until the club ends (next different title or stream flush).
        self._pending_complete = payload
        return []

    def flush(self) -> list[str]:
        if self._open_key is None or self._open_node is None:
            self._open_key = None
            self._open_node = None
            self._pending_complete = None
            return []

        frames: list[str] = []
        payload = self._pending_complete
        if payload is None:
            _, title = self._open_key
            payload = {"summary": title}
        frames.append(node_complete_event(self._open_node, payload))
        self._open_key = None
        self._open_node = None
        self._pending_complete = None
        return frames
